import os
import sqlite3
import requests
import pandas as pd
from datetime import datetime
import bcrypt

# Sessão HTTP reutilizada para todas as chamadas ao Turso. Usar uma única
# requests.Session (em vez de requests.post avulso a cada chamada) permite
# manter a conexão TCP/TLS viva (keep-alive) entre uma consulta e outra,
# evitando pagar um novo handshake a cada requisição — a maior causa de
# lentidão percebida no app, já que cada tela faz várias consultas.
_http_session = requests.Session()

# Cache leve para listas de referência (funcionários, feriados, usuários) que
# mudam raramente mas são consultadas em quase toda tela. Usa st.cache_data
# quando o Streamlit está disponível (produção); vira um "no-op" transparente
# fora dele (ex.: scripts/testes locais que importam este módulo sozinho).
try:
    import streamlit as _st_cache
    _cache_data = _st_cache.cache_data
except Exception:
    def _cache_data(*args, **kwargs):
        def _decorator(func):
            func.clear = lambda: None  # compatível com as chamadas .clear() abaixo
            return func
        return _decorator


def _limpar_cache(func):
    """Invalida o cache de uma função decorada com @_cache_data, se houver."""
    clear = getattr(func, "clear", None)
    if callable(clear):
        clear()

# ============= CONEXÃO COM O BANCO (Turso / libSQL na nuvem) =============
#
# Este app roda no Streamlit Community Cloud, cujo disco local é apagado a
# cada reinício/deploy. Por isso os dados NÃO ficam mais num arquivo .db
# local: ficam no Turso (banco SQLite hospedado na nuvem, gratuito).
#
# A conexão é feita via API HTTP do Turso (protocolo "Hrana v2"), usando
# apenas a biblioteca "requests" (sem depender de pacotes experimentais).
# Toda a lógica de SQL do restante deste arquivo permanece igual à versão
# original em SQLite local (mesmos nomes de função, mesmos placeholders "?").

def _get_config(nome):
    """Lê a configuração primeiro dos Secrets do Streamlit Cloud e, se não
    encontrar (ex.: rodando localmente), cai para variável de ambiente."""
    try:
        import streamlit as st
        if nome in st.secrets:
            return st.secrets[nome]
    except Exception:
        pass
    return os.environ.get(nome)


TURSO_DATABASE_URL = _get_config("TURSO_DATABASE_URL")
TURSO_AUTH_TOKEN = _get_config("TURSO_AUTH_TOKEN")


def _to_arg(v):
    """Converte um valor Python para o formato de argumento tipado que a
    API do Turso espera."""
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        return {"type": "integer", "value": str(int(v))}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    return {"type": "text", "value": str(v)}


def _from_val(cell):
    """Converte um valor tipado devolvido pela API do Turso de volta para
    um tipo nativo do Python (igual ao que o sqlite3 devolveria)."""
    t = cell.get("type")
    if t == "null":
        return None
    if t == "integer":
        return int(cell["value"])
    if t == "float":
        return float(cell["value"])
    if t == "text":
        return cell["value"]
    if t == "blob":
        return cell.get("value")
    return cell.get("value")


class TursoCursor:
    """Objeto compatível com um cursor do sqlite3 (o suficiente para o que
    este projeto usa: execute, fetchone, fetchall, description, lastrowid)."""

    def __init__(self, conn):
        self._conn = conn
        self.description = None
        self._rows = []
        self.lastrowid = None
        self.rowcount = 0

    def execute(self, sql, params=None):
        cols, rows, lastrowid, affected = self._conn._raw_execute(sql, params)
        self.description = [(c,) for c in cols] if cols else None
        self._rows = rows
        self.lastrowid = lastrowid
        self.rowcount = affected
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows

    def __iter__(self):
        return iter(self._rows)


class TursoConnection:
    """Conexão compatível com o suficiente da API do sqlite3.Connection
    (execute, cursor, commit, close) para não precisar reescrever o
    restante deste arquivo."""

    def __init__(self, url, token):
        # Aceita tanto "libsql://xxx.turso.io" quanto "https://xxx.turso.io"
        http_url = url.replace("libsql://", "https://").replace("wss://", "https://")
        self.http_url = http_url.rstrip("/") + "/v2/pipeline"
        self.token = token

    def _raw_execute(self, sql, params=None):
        args = [_to_arg(p) for p in (params or [])]
        stmt = {"sql": sql}
        if args:
            stmt["args"] = args
        body = {"requests": [{"type": "execute", "stmt": stmt}, {"type": "close"}]}
        resp = _http_session.post(
            self.http_url,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            json=body,
            timeout=30,
        )
        resp.raise_for_status()
        j = resp.json()
        result = j["results"][0]
        if result["type"] == "error":
            msg = result.get("error", {}).get("message", "Erro no banco de dados")
            code = result.get("error", {}).get("code", "")
            if "CONSTRAINT" in code:
                raise sqlite3.IntegrityError(msg)
            raise sqlite3.OperationalError(msg)
        r = result["response"]["result"]
        cols = [c["name"] for c in r.get("cols", [])]
        rows = [[_from_val(cell) for cell in row] for row in r.get("rows", [])]
        lastrowid = r.get("last_insert_rowid")
        lastrowid = int(lastrowid) if lastrowid not in (None, "") else None
        affected = r.get("affected_row_count", 0) or 0
        return cols, rows, lastrowid, affected

    def execute(self, sql, params=None):
        cur = TursoCursor(self)
        cur.execute(sql, params)
        return cur

    def cursor(self):
        return TursoCursor(self)

    def commit(self):
        # Cada chamada HTTP já é commitada individualmente pelo Turso
        # (não há transação pendente para confirmar).
        pass

    def close(self):
        pass

def conectar():
    if not TURSO_DATABASE_URL or not TURSO_AUTH_TOKEN:
        raise RuntimeError(
            "Configuração do banco na nuvem não encontrada. Defina "
            "TURSO_DATABASE_URL e TURSO_AUTH_TOKEN nos Secrets do Streamlit "
            "(ou como variáveis de ambiente)."
        )
    return TursoConnection(TURSO_DATABASE_URL, TURSO_AUTH_TOKEN)


def _query_df(sql, params=None):
    """Executa uma consulta e devolve um pandas DataFrame (substitui o uso
    de pd.read_sql, que dependia da API interna do sqlite3)."""
    conn = conectar()
    cur = conn.cursor()
    cur.execute(sql, params or [])
    cols = [d[0] for d in cur.description] if cur.description else []
    rows = cur.fetchall()
    conn.close()
    return pd.DataFrame(rows, columns=cols)


def inicializar_banco():
    """Cria todas as tabelas necessárias no banco de dados."""
    conn = conectar()
    c = conn.cursor()

    # Tabela de Usuários (NOVO)
    c.execute("""
        CREATE TABLE IF NOT EXISTS usuarios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            senha_hash TEXT NOT NULL,
            eh_admin BOOLEAN DEFAULT 0,
            id_funcionario INTEGER REFERENCES funcionarios(id),
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Tabela de Funcionários
    c.execute("""
        CREATE TABLE IF NOT EXISTS funcionarios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT UNIQUE NOT NULL,
            carga_horaria REAL NOT NULL DEFAULT 8.0,
            salario REAL NOT NULL DEFAULT 0,
            divisor_horas REAL
        )
    """)

    # Tabela de Registros Diários
    c.execute("""
        CREATE TABLE IF NOT EXISTS registros (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            data DATE NOT NULL,
            id_funcionario INTEGER NOT NULL,
            entrada TEXT,
            saida TEXT,
            saldo_decimal REAL NOT NULL,
            descontou_almoco BOOLEAN,
            falta_injustificada BOOLEAN,
            FOREIGN KEY(id_funcionario) REFERENCES funcionarios(id),
            UNIQUE(data, id_funcionario)
        )
    """)

    # Tabela de Ajustes (Extrato)
    c.execute("""
        CREATE TABLE IF NOT EXISTS ajustes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            data DATE NOT NULL,
            id_funcionario INTEGER NOT NULL,
            valor_decimal REAL NOT NULL,
            motivo TEXT NOT NULL,
            FOREIGN KEY(id_funcionario) REFERENCES funcionarios(id)
        )
    """)

    # Tabela de Feriados
    c.execute("""
        CREATE TABLE IF NOT EXISTS feriados (
            data DATE PRIMARY KEY,
            descricao TEXT
        )
    """)

    # Tabela de Fechamentos Mensais (transferência ao banco de horas ou
    # pagamento de horas extras). Um fechamento por funcionário e mês.
    c.execute("""
        CREATE TABLE IF NOT EXISTS fechamentos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            id_funcionario INTEGER NOT NULL,
            ano_mes TEXT NOT NULL,
            tipo TEXT NOT NULL,
            horas REAL NOT NULL,
            data_pagamento DATE,
            UNIQUE(id_funcionario, ano_mes),
            FOREIGN KEY(id_funcionario) REFERENCES funcionarios(id)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS vigencias (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            id_funcionario INTEGER NOT NULL,
            inicio DATE NOT NULL,
            carga_horaria REAL NOT NULL,
            salario REAL NOT NULL,
            divisor_horas REAL,
            UNIQUE(id_funcionario, inicio),
            FOREIGN KEY(id_funcionario) REFERENCES funcionarios(id)
        )
    """)
    # Migração: garantir que bancos antigos (criados antes desta versão) ganhem
    # a coluna id_funcionario na tabela usuarios, sem perder dados existentes.
    c.execute("PRAGMA table_info(usuarios)")
    colunas_usuarios = [col[1] for col in c.fetchall()]
    if 'id_funcionario' not in colunas_usuarios:
        c.execute("ALTER TABLE usuarios ADD COLUMN id_funcionario INTEGER REFERENCES funcionarios(id)")

    # Migração: marca de "dia de compensação" nos registros (sábado/domingo/feriado
    # trabalhado sem multiplicador). Registros existentes ficam com 0.
    c.execute("PRAGMA table_info(registros)")
    if 'compensacao' not in [col[1] for col in c.fetchall()]:
        c.execute("ALTER TABLE registros ADD COLUMN compensacao INTEGER DEFAULT 0")

    # Migração: carga horária diária por funcionário (padrão 8h para os existentes).
    conn.close()
    _garantir_colunas_funcionarios()
    conn = conectar()
    c = conn.cursor()

    # Verificar se há usuário admin, se não houver criar um padrão de emergência
    # (isso só deve acontecer se todos os administradores forem removidos)
    c.execute("SELECT COUNT(*) FROM usuarios WHERE eh_admin = 1")
    if c.fetchone()[0] == 0:
        try:
            senha_hash = bcrypt.hashpw(b"admin123", bcrypt.gensalt()).decode('utf-8')
            c.execute("INSERT INTO usuarios (username, senha_hash, eh_admin) VALUES (?, ?, ?)",
                     ("admin", senha_hash, 1))
        except sqlite3.IntegrityError:
            # Usuário 'admin' já existe (dado legado) - ignorar
            pass

    conn.close()

    # Popular feriados padrão (Rio de Janeiro) na primeira execução
    seed_feriados_padrao()

# ============= FUNÇÕES DE AUTENTICAÇÃO =============

def hash_senha(senha):
    """Gera hash seguro da senha usando bcrypt."""
    return bcrypt.hashpw(senha.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

def verificar_senha(senha, hash_armazenado):
    """Verifica se a senha corresponde ao hash armazenado."""
    return bcrypt.checkpw(senha.encode('utf-8'), hash_armazenado.encode('utf-8'))

def criar_usuario(username, senha, eh_admin=False, id_funcionario=None):
    """Cria um novo usuário. Se id_funcionario for informado, este login fica
    restrito a lançar o ponto apenas desse funcionário (sem editar/excluir)."""
    conn = conectar()
    try:
        senha_hash = hash_senha(senha)
        conn.execute("INSERT INTO usuarios (username, senha_hash, eh_admin, id_funcionario) VALUES (?, ?, ?, ?)",
                    (username, senha_hash, eh_admin, id_funcionario))
        conn.commit()
        _limpar_cache(listar_usuarios)
        return True, "Usuário criado com sucesso!"
    except sqlite3.IntegrityError:
        return False, "Usuário já existe!"
    except Exception as e:
        return False, f"Erro ao criar usuário: {e}"
    finally:
        conn.close()

def autenticar_usuario(username, senha):
    """Autentica um usuário. Retorna (sucesso, username, eh_admin, id_funcionario)."""
    conn = conectar()
    cursor = conn.execute("SELECT id, senha_hash, eh_admin, id_funcionario FROM usuarios WHERE username = ?", (username,))
    resultado = cursor.fetchone()
    conn.close()

    if resultado is None:
        return False, None, None, None

    id_usuario, hash_armazenado, eh_admin, id_funcionario = resultado
    if verificar_senha(senha, hash_armazenado):
        return True, username, eh_admin, id_funcionario
    return False, None, None, None

@_cache_data(ttl=30)
def listar_usuarios():
    """Lista todos os usuários (apenas para admin), com o nome do funcionário vinculado.
    Cacheado por 30s (invalidado explicitamente ao criar/deletar usuário ou
    alterar permissão de admin) para evitar uma ida ao banco a cada rerun."""
    return _query_df("""
        SELECT u.id, u.username, u.eh_admin,
               COALESCE(f.nome, '—') as funcionario_vinculado,
               u.criado_em
        FROM usuarios u
        LEFT JOIN funcionarios f ON f.id = u.id_funcionario
        ORDER BY u.username
    """)

def deletar_usuario(username):
    """Deleta um usuário."""
    conn = conectar()
    try:
        conn.execute("DELETE FROM usuarios WHERE username = ?", (username,))
        conn.commit()
        _limpar_cache(listar_usuarios)
        return True, "Usuário deletado!"
    except Exception as e:
        return False, f"Erro ao deletar: {e}"
    finally:
        conn.close()

def alterar_admin(username, eh_admin):
    """Altera permissão de admin do usuário."""
    conn = conectar()
    try:
        conn.execute("UPDATE usuarios SET eh_admin = ? WHERE username = ?", (eh_admin, username))
        conn.commit()
        _limpar_cache(listar_usuarios)
        return True, "Permissão atualizada!"
    except Exception as e:
        return False, f"Erro: {e}"
    finally:
        conn.close()

def alterar_vinculo_usuario(username, id_funcionario, eh_admin=False):
    """Vincula um login existente a um funcionário (ou desvincula com None) e
    define se ele é administrador. Usuário comum vinculado lança só o próprio
    ponto (nome travado); admin vinculado continua admin, com o próprio nome
    já selecionado no lançamento."""
    conn = conectar()
    try:
        conn.execute("UPDATE usuarios SET id_funcionario = ?, eh_admin = ? WHERE username = ?",
                     (None if id_funcionario is None else int(id_funcionario), 1 if eh_admin else 0, username))
        conn.commit()
        _limpar_cache(listar_usuarios)
        return True, "Vínculo atualizado! O usuário precisa sair e entrar de novo para valer."
    except Exception as e:
        return False, f"Erro: {e}"
    finally:
        conn.close()

def login_bloqueado(id_funcionario):
    """True se o login está vinculado a um funcionário desligado (inativo)."""
    if id_funcionario is None:
        return False
    conn = conectar()
    try:
        row = conn.execute("SELECT COALESCE(ativo, 1) FROM funcionarios WHERE id = ?",
                           (int(id_funcionario),)).fetchone()
        return row is not None and int(row[0]) == 0
    except Exception:
        return False
    finally:
        conn.close()

def alterar_senha(username, senha_atual, senha_nova):
    """Permite que o próprio usuário troque sua senha, validando a senha atual."""
    conn = conectar()
    try:
        cursor = conn.execute("SELECT senha_hash FROM usuarios WHERE username = ?", (username,))
        resultado = cursor.fetchone()
        if resultado is None:
            return False, "Usuário não encontrado."

        hash_atual = resultado[0]
        if not verificar_senha(senha_atual, hash_atual):
            return False, "Senha atual incorreta."

        novo_hash = hash_senha(senha_nova)
        conn.execute("UPDATE usuarios SET senha_hash = ? WHERE username = ?", (novo_hash, username))
        conn.commit()
        return True, "Senha alterada com sucesso!"
    except Exception as e:
        return False, f"Erro ao alterar senha: {e}"
    finally:
        conn.close()

def redefinir_senha_admin(username_alvo, nova_senha):
    """Permite que um administrador redefina a senha de qualquer usuário,
    sem precisar informar a senha atual."""
    conn = conectar()
    try:
        cursor = conn.execute("SELECT id FROM usuarios WHERE username = ?", (username_alvo,))
        if cursor.fetchone() is None:
            return False, "Usuário não encontrado."

        novo_hash = hash_senha(nova_senha)
        conn.execute("UPDATE usuarios SET senha_hash = ? WHERE username = ?", (novo_hash, username_alvo))
        conn.commit()
        return True, f"Senha de '{username_alvo}' redefinida com sucesso!"
    except Exception as e:
        return False, f"Erro ao redefinir senha: {e}"
    finally:
        conn.close()

# ============= FUNÇÕES DE FUNCIONÁRIOS =============

def adicionar_funcionario(nome, carga_horaria=8.0, salario=0.0):
    """Adiciona um novo funcionário com carga horária diária (h) e salário mensal (R$)."""
    conn = conectar()
    try:
        conn.execute("INSERT INTO funcionarios (nome, carga_horaria, salario) VALUES (?, ?, ?)",
                     (nome, float(carga_horaria), float(salario)))
        conn.commit()
        _limpar_cache(listar_funcionarios)
        return True
    except sqlite3.IntegrityError:
        return False  # Já existe
    finally:
        conn.close()

COLUNAS_FUNCIONARIOS = {
    "carga_horaria": "REAL NOT NULL DEFAULT 8.0",
    "salario": "REAL NOT NULL DEFAULT 0",
    "divisor_horas": "REAL",
    "ativo": "INTEGER NOT NULL DEFAULT 1",
}

def _garantir_colunas_funcionarios():
    """Cria as colunas novas de funcionarios (carga horária, salário, divisor)
    se ainda não existirem. Idempotente."""
    conn = conectar()
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(funcionarios)").fetchall()]
        for nome, tipo in COLUNAS_FUNCIONARIOS.items():
            if nome not in cols:
                conn.execute(f"ALTER TABLE funcionarios ADD COLUMN {nome} {tipo}")
    finally:
        conn.close()

@_cache_data(ttl=30)
def listar_funcionarios():
    """Lista todos os funcionários. Cacheado por 30s (invalidado explicitamente
    ao adicionar/remover funcionário) — é a consulta mais repetida do app,
    chamada em praticamente toda tela."""
    df = _query_df("SELECT * FROM funcionarios ORDER BY nome")
    if any(c not in df.columns for c in COLUNAS_FUNCIONARIOS):
        # Banco criado antes das colunas novas (carga horária, salário): migra na hora.
        _garantir_colunas_funcionarios()
        df = _query_df("SELECT * FROM funcionarios ORDER BY nome")
    return df

def atualizar_salario(id_funcionario, salario, divisor_horas=None):
    """Atualiza salário mensal (R$) e divisor de horas (None/0 = automático pela carga)."""
    conn = conectar()
    try:
        div = float(divisor_horas) if divisor_horas else None
        conn.execute("UPDATE funcionarios SET salario = ?, divisor_horas = ? WHERE id = ?",
                     (float(salario), div, id_funcionario))
        conn.commit()
        _limpar_cache(listar_funcionarios)
        return True
    except Exception:
        return False
    finally:
        conn.close()

def _parametros_base(conn, id_funcionario):
    cur = conn.execute("SELECT carga_horaria, salario, divisor_horas FROM funcionarios WHERE id = ?", (id_funcionario,))
    r = cur.fetchone()
    return (float(r[0]), float(r[1] or 0), r[2]) if r else (8.0, 0.0, None)


def _listar_vigencias_conn(conn, id_funcionario):
    cur = conn.execute(
        "SELECT inicio, carga_horaria, salario, divisor_horas FROM vigencias WHERE id_funcionario = ? ORDER BY inicio",
        (id_funcionario,))
    return [(str(i)[:10], float(c), float(s or 0), d) for i, c, s, d in cur.fetchall()]


def _recalcular_registros(conn, id_funcionario, desde=None):
    """Recalcula o saldo dos registros (a partir de 'desde', se informado) usando a carga vigente em cada data."""
    import regras as rg
    base = _parametros_base(conn, id_funcionario)
    vig = _listar_vigencias_conn(conn, id_funcionario)
    fer_df = listar_feriados()
    feriados = set(fer_df['data'].astype(str).tolist()) if not fer_df.empty else set()
    sql = ("SELECT id, data, entrada, saida, descontou_almoco, falta_injustificada, compensacao "
           "FROM registros WHERE id_funcionario = ?")
    params = [id_funcionario]
    if desde:
        sql += " AND data >= ?"
        params.append(str(desde)[:10])
    qtd = 0
    for reg_id, data, ent, sai, desc_alm, falta, comp in conn.execute(sql, tuple(params)).fetchall():
        carga = float(rg.parametros_na_data(str(data), base, vig)[0])
        if falta:
            novo, novo_desc = -carga, False
        elif ent and sai:
            # Se o almoço não foi descontado num turno longo, foi ignorado de propósito: preserva isso.
            h1, m1 = map(int, ent.split(':')); h2, m2 = map(int, sai.split(':'))
            span = (h2 * 60 + m2) - (h1 * 60 + m1)
            ignorar = (not desc_alm) and span > 360
            novo, novo_desc = rg.calcular_saldo(ent, sai, str(data), str(data) in feriados, ignorar, carga,
                                               bool(comp))
        else:
            continue
        conn.execute("UPDATE registros SET saldo_decimal = ?, descontou_almoco = ? WHERE id = ?",
                     (novo, 1 if novo_desc else 0, reg_id))
        qtd += 1
    return qtd


def atualizar_carga_horaria(id_funcionario, carga_horaria):
    """
    Altera a carga horária BASE (vale antes da primeira vigência) e RECALCULA o saldo dos
    registros do funcionário respeitando as vigências. Retorna (ok, qtd_registros_recalculados).
    """
    conn = conectar()
    try:
        conn.execute("UPDATE funcionarios SET carga_horaria = ? WHERE id = ?", (float(carga_horaria), id_funcionario))
        qtd = _recalcular_registros(conn, id_funcionario)
        conn.commit()
        _limpar_cache(listar_funcionarios)
        return True, qtd
    except Exception:
        return False, 0
    finally:
        conn.close()


def listar_vigencias(id_funcionario):
    """Vigências do funcionário (lista de dicts, da mais antiga à mais recente)."""
    conn = conectar()
    try:
        return [dict(inicio=i, carga_horaria=c, salario=s, divisor_horas=d)
                for i, c, s, d in _listar_vigencias_conn(conn, id_funcionario)]
    except Exception:
        return []
    finally:
        conn.close()


def listar_todas_vigencias():
    """{id_funcionario: [(inicio, carga, salario, divisor), ...]} para relatórios."""
    try:
        df = _query_df("SELECT id_funcionario, inicio, carga_horaria, salario, divisor_horas FROM vigencias ORDER BY inicio")
    except Exception:
        return {}
    out = {}
    for _, r in df.iterrows():
        d = r['divisor_horas']
        d = None if d is None or d != d else float(d)
        out.setdefault(int(r['id_funcionario']), []).append(
            (str(r['inicio'])[:10], float(r['carga_horaria']), float(r['salario'] or 0), d))
    return out


def parametros_na_data(id_funcionario, data_str):
    """(carga_horaria, salario, divisor) vigentes do funcionário na data."""
    import regras as rg
    conn = conectar()
    try:
        return rg.parametros_na_data(data_str, _parametros_base(conn, id_funcionario),
                                     _listar_vigencias_conn(conn, id_funcionario))
    finally:
        conn.close()


def salvar_vigencia(id_funcionario, inicio, carga_horaria, salario, divisor_horas=None):
    """
    Cria (ou substitui, se já existir a mesma data) uma vigência e recalcula os registros
    a partir da data de início. Registros anteriores NÃO são alterados.
    Retorna (ok, qtd_recalculados).
    """
    conn = conectar()
    try:
        ini = str(inicio)[:10]
        div = float(divisor_horas) if divisor_horas else None
        conn.execute("DELETE FROM vigencias WHERE id_funcionario = ? AND inicio = ?", (id_funcionario, ini))
        conn.execute(
            "INSERT INTO vigencias (id_funcionario, inicio, carga_horaria, salario, divisor_horas) VALUES (?, ?, ?, ?, ?)",
            (id_funcionario, ini, float(carga_horaria), float(salario), div))
        qtd = _recalcular_registros(conn, id_funcionario, ini)
        conn.commit()
        return True, qtd
    except Exception:
        return False, 0
    finally:
        conn.close()


def excluir_vigencia(id_funcionario, inicio):
    """Remove uma vigência e recalcula os registros a partir dela (voltam aos parâmetros anteriores)."""
    conn = conectar()
    try:
        ini = str(inicio)[:10]
        conn.execute("DELETE FROM vigencias WHERE id_funcionario = ? AND inicio = ?", (id_funcionario, ini))
        qtd = _recalcular_registros(conn, id_funcionario, ini)
        conn.commit()
        return True, qtd
    except Exception:
        return False, 0
    finally:
        conn.close()

def definir_ativo_funcionario(id_funcionario, ativo):
    """Desativa (desligado) ou reativa um funcionário. O histórico de horas,
    ajustes e fechamentos é mantido; inativos somem das telas de lançamento."""
    conn = conectar()
    try:
        conn.execute("UPDATE funcionarios SET ativo = ? WHERE id = ?", (1 if ativo else 0, id_funcionario))
        conn.commit()
        _limpar_cache(listar_funcionarios)
        return True
    except Exception:
        return False
    finally:
        conn.close()

def deletar_funcionario(id_funcionario):
    """Exclui DEFINITIVAMENTE um funcionário e todo o seu histórico. Procura no
    banco todas as tabelas que apontam para o funcionário (inclusive tabelas
    antigas que não estão no código): apaga as linhas dele e, em usuarios,
    apenas desfaz o vínculo do login. Retorna (sucesso, mensagem_de_erro)."""
    conn = conectar()
    try:
        tabelas = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall()]
        for t in tabelas:
            if t == "funcionarios":
                continue
            cols_fk = {r[3] for r in conn.execute(f'PRAGMA foreign_key_list("{t}")').fetchall()
                       if str(r[2]).lower() == "funcionarios"}
            cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{t}")').fetchall()}
            if "id_funcionario" in cols:
                cols_fk.add("id_funcionario")
            for col in cols_fk:
                if t == "usuarios":
                    # Login de usuário comum some junto com o funcionário;
                    # login de administrador é mantido, só perde o vínculo.
                    conn.execute(f'DELETE FROM "{t}" WHERE "{col}" = ? AND COALESCE(eh_admin, 0) = 0', (id_funcionario,))
                    conn.execute(f'UPDATE "{t}" SET "{col}" = NULL WHERE "{col}" = ?', (id_funcionario,))
                else:
                    conn.execute(f'DELETE FROM "{t}" WHERE "{col}" = ?', (id_funcionario,))
        conn.execute("DELETE FROM funcionarios WHERE id = ?", (id_funcionario,))
        conn.commit()
        return True, ""
    except Exception as e:
        return False, str(e)
    finally:
        _limpar_cache(listar_funcionarios)
        _limpar_cache(listar_usuarios)
        conn.close()

# ============= FUNÇÕES DE REGISTROS =============

def registrar_ponto(data, id_funcionario, entrada, saida, saldo_decimal, descontou_almoco, falta_injustificada,
                    compensacao=False):
    """Registra um ponto (entrada/saída)."""
    conn = conectar()
    try:
        conn.execute("""
            INSERT INTO registros (data, id_funcionario, entrada, saida, saldo_decimal, descontou_almoco,
                                   falta_injustificada, compensacao)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (data, id_funcionario, entrada, saida, saldo_decimal, descontou_almoco, falta_injustificada,
              1 if compensacao else 0))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    except Exception as e:
        return False
    finally:
        conn.close()

def registrar_entrada(data, id_funcionario, entrada):
    """Registra apenas a entrada."""
    conn = conectar()
    try:
        conn.execute("""
            INSERT INTO registros (data, id_funcionario, entrada, saida, saldo_decimal, descontou_almoco, falta_injustificada)
            VALUES (?, ?, ?, '', 0.0, 0, 0)
        """, (data, id_funcionario, entrada))
        conn.commit()
        return True
    except Exception as e:
        return False
    finally:
        conn.close()

def registrar_saida(data, id_funcionario, saida, saldo_decimal, descontou_almoco, compensacao=False):
    """Registra a saída e calcula o saldo."""
    conn = conectar()
    try:
        conn.execute("""
            UPDATE registros
            SET saida = ?, saldo_decimal = ?, descontou_almoco = ?, compensacao = ?
            WHERE data = ? AND id_funcionario = ?
        """, (saida, saldo_decimal, descontou_almoco, 1 if compensacao else 0, data, id_funcionario))
        conn.commit()
        return True
    except Exception as e:
        return False
    finally:
        conn.close()

def obter_registro_diario(data, id_funcionario):
    """Obtém o registro de um funcionário em uma data específica."""
    conn = conectar()
    cursor = conn.execute("SELECT entrada, saida, falta_injustificada, compensacao FROM registros "
                          "WHERE data = ? AND id_funcionario = ?", (data, id_funcionario))
    row = cursor.fetchone()
    conn.close()
    return row

def atualizar_ponto_completo(data, id_funcionario, entrada, saida, saldo_decimal, descontou_almoco, falta_injustificada,
                             compensacao=False):
    """Atualiza um ponto completo (edição/correção)."""
    conn = conectar()
    try:
        conn.execute("""
            UPDATE registros
            SET entrada = ?, saida = ?, saldo_decimal = ?, descontou_almoco = ?, falta_injustificada = ?,
                compensacao = ?
            WHERE data = ? AND id_funcionario = ?
        """, (entrada, saida, saldo_decimal, descontou_almoco, falta_injustificada, 1 if compensacao else 0,
              data, id_funcionario))
        conn.commit()
        return True
    except Exception as e:
        return False
    finally:
        conn.close()

def excluir_ponto(data, id_funcionario):
    """Deleta um registro de ponto."""
    conn = conectar()
    try:
        conn.execute("DELETE FROM registros WHERE data = ? AND id_funcionario = ?", (data, id_funcionario))
        conn.commit()
        return True
    except Exception as e:
        return False
    finally:
        conn.close()

# ============= FUNÇÕES DE AJUSTES =============

def registrar_ajuste(data, id_funcionario, valor_decimal, motivo):
    """Registra um ajuste (saque/crédito)."""
    conn = conectar()
    try:
        conn.execute("INSERT INTO ajustes (data, id_funcionario, valor_decimal, motivo) VALUES (?, ?, ?, ?)",
                    (data, id_funcionario, valor_decimal, motivo))
        conn.commit()
        return True
    except Exception as e:
        return False
    finally:
        conn.close()

def listar_ajustes_funcionario(id_funcionario):
    """Lista os ajustes de um funcionário, com o id, para correção/exclusão (admin)."""
    return _query_df("SELECT id, data, valor_decimal, motivo FROM ajustes WHERE id_funcionario = ? ORDER BY data, id",
                     (id_funcionario,))

def atualizar_ajuste(id_ajuste, data, valor_decimal, motivo):
    """Corrige data, valor e motivo de um ajuste existente (admin)."""
    conn = conectar()
    try:
        conn.execute("UPDATE ajustes SET data = ?, valor_decimal = ?, motivo = ? WHERE id = ?",
                    (data, valor_decimal, motivo, id_ajuste))
        conn.commit()
        return True
    except Exception as e:
        return False
    finally:
        conn.close()

def excluir_ajuste(id_ajuste):
    """Exclui um ajuste pelo id (admin)."""
    conn = conectar()
    try:
        conn.execute("DELETE FROM ajustes WHERE id = ?", (id_ajuste,))
        conn.commit()
        return True
    except Exception as e:
        return False
    finally:
        conn.close()

# ============= FECHAMENTO MENSAL (BANCO DE HORAS / PAGAMENTO) =============

def obter_saldo_mes(id_funcionario, ano_mes):
    """Soma dos saldos dos registros diários do funcionário no mês ('AAAA-MM')."""
    df = _query_df(
        "SELECT COALESCE(SUM(saldo_decimal), 0.0) AS saldo FROM registros "
        "WHERE id_funcionario = ? AND strftime('%Y-%m', data) = ?",
        (id_funcionario, ano_mes))
    return round(float(df['saldo'].iloc[0]), 2)

def obter_fechamento(id_funcionario, ano_mes):
    """Retorna o fechamento do mês como dict, ou None se o mês está em aberto."""
    df = _query_df(
        "SELECT id, tipo, horas, data_pagamento FROM fechamentos "
        "WHERE id_funcionario = ? AND ano_mes = ?", (id_funcionario, ano_mes))
    if df.empty:
        return None
    return df.iloc[0].to_dict()

def listar_fechamentos_funcionario(id_funcionario):
    """Histórico de fechamentos do funcionário (mais recente primeiro)."""
    return _query_df(
        "SELECT ano_mes, tipo, horas, data_pagamento FROM fechamentos "
        "WHERE id_funcionario = ? ORDER BY ano_mes DESC", (id_funcionario,))

def obter_saldos_mes(ano_mes):
    """Saldo (soma dos registros diários) de todos os funcionários no mês
    ('AAAA-MM'), numa única consulta. Retorna {id_funcionario: saldo}."""
    df = _query_df(
        "SELECT id_funcionario, COALESCE(SUM(saldo_decimal), 0.0) AS saldo FROM registros "
        "WHERE strftime('%Y-%m', data) = ? GROUP BY id_funcionario", (ano_mes,))
    return {int(r['id_funcionario']): round(float(r['saldo']), 2) for _, r in df.iterrows()}

def listar_registros_mes(ano_mes):
    """Registros de todos os funcionários no mês ('AAAA-MM'), numa única
    consulta. Retorna {id_funcionario: {'AAAA-MM-DD': (entrada, saida, falta)}}."""
    df = _query_df(
        "SELECT id_funcionario, data, entrada, saida, falta_injustificada FROM registros "
        "WHERE strftime('%Y-%m', data) = ?", (ano_mes,))
    saida = {}
    for _, r in df.iterrows():
        saida.setdefault(int(r['id_funcionario']), {})[str(r['data'])[:10]] = (
            r['entrada'] or "", r['saida'] or "", bool(r['falta_injustificada']))
    return saida

def primeiro_registro_por_funcionario():
    """Data do primeiro lançamento de cada funcionário: {id: 'AAAA-MM-DD'}.
    Usada para não cobrar dias anteriores à entrada do funcionário no sistema."""
    df = _query_df("SELECT id_funcionario, MIN(data) AS primeiro FROM registros GROUP BY id_funcionario")
    return {int(r['id_funcionario']): str(r['primeiro'])[:10] for _, r in df.iterrows()}

def listar_fechamentos_mes(ano_mes):
    """Fechamentos de todos os funcionários no mês, numa única consulta.
    Retorna {id_funcionario: {'tipo', 'horas', 'data_pagamento'}}."""
    df = _query_df(
        "SELECT id_funcionario, tipo, horas, data_pagamento FROM fechamentos "
        "WHERE ano_mes = ?", (ano_mes,))
    return {int(r['id_funcionario']): {'tipo': r['tipo'], 'horas': float(r['horas']),
                                       'data_pagamento': r['data_pagamento']}
            for _, r in df.iterrows()}

def transferir_mes_para_banco(id_funcionario, ano_mes):
    """Marca o mês como transferido ao banco de horas (não altera valores).
    Retorna (sucesso, mensagem)."""
    saldo = obter_saldo_mes(id_funcionario, ano_mes)
    conn = conectar()
    try:
        conn.execute(
            "INSERT INTO fechamentos (id_funcionario, ano_mes, tipo, horas) VALUES (?, ?, 'BANCO', ?)",
            (id_funcionario, ano_mes, saldo))
        conn.commit()
        return True, f"Saldo de {saldo:+.2f} h transferido ao banco de horas."
    except sqlite3.IntegrityError:
        return False, "Este mês já está fechado para o funcionário."
    except Exception as e:
        return False, "Erro ao transferir o mês para o banco de horas."
    finally:
        conn.close()

def desfazer_transferencia_banco(id_funcionario, ano_mes):
    """Desfaz a marcação de transferência ao banco de horas do mês (não altera
    nenhum valor de horas; o mês volta a ficar em aberto). Só vale para
    fechamento do tipo BANCO: pagamentos de horas extras não são desfeitos aqui.
    Retorna (sucesso, mensagem)."""
    fech = obter_fechamento(id_funcionario, ano_mes)
    if fech is None:
        return False, "Este mês não está fechado para o funcionário."
    if fech['tipo'] != 'BANCO':
        return False, "Só é possível desfazer transferências ao banco de horas; pagamentos se corrigem por ajuste."
    conn = conectar()
    try:
        conn.execute("DELETE FROM fechamentos WHERE id_funcionario = ? AND ano_mes = ? AND tipo = 'BANCO'",
                    (id_funcionario, ano_mes))
        conn.commit()
        return True, "Transferência ao banco de horas desfeita; o mês voltou a ficar em aberto."
    except Exception as e:
        return False, "Erro ao desfazer a transferência."
    finally:
        conn.close()

def _ultimo_dia_competencia(ano_mes):
    import calendar
    a, m = int(ano_mes[:4]), int(ano_mes[5:7])
    return f"{a:04d}-{m:02d}-{calendar.monthrange(a, m)[1]:02d}"

def _motivo_pagamento(ano_mes, data_pagamento):
    ano, mes = ano_mes.split('-')
    d = str(data_pagamento)[:10]
    return f"Pagamento de horas extras - competência {mes}/{ano} (pago em {d[8:10]}/{d[5:7]}/{d[:4]})"

def listar_pagamentos_a_corrigir():
    """Pagamentos de horas extras já feitos cujo ajuste NÃO está datado no último dia da competência."""
    df = _query_df(
        "SELECT f.id_funcionario, fu.nome AS nome, f.ano_mes, f.horas, f.data_pagamento, "
        "a.id AS id_ajuste, a.data AS data_ajuste, a.valor_decimal "
        "FROM fechamentos f JOIN funcionarios fu ON fu.id = f.id_funcionario "
        "JOIN ajustes a ON a.id_funcionario = f.id_funcionario "
        "AND a.motivo LIKE 'Pagamento de horas extras - competência ' || substr(f.ano_mes, 6, 2) || '/' || substr(f.ano_mes, 1, 4) || '%' "
        "WHERE f.tipo = 'PAGAMENTO' ORDER BY f.ano_mes, fu.nome")
    if df.empty:
        return []
    saida = []
    for _, r in df.iterrows():
        nova = _ultimo_dia_competencia(r['ano_mes'])
        if str(r['data_ajuste'])[:10] != nova:
            saida.append(dict(id_ajuste=int(r['id_ajuste']), nome=r['nome'], ano_mes=r['ano_mes'],
                              horas=float(r['valor_decimal']), data_atual=str(r['data_ajuste'])[:10],
                              data_nova=nova, data_pagamento=str(r['data_pagamento'])[:10]))
    return saida

def corrigir_datas_pagamentos(ids_ajuste=None):
    """Move a data dos ajustes de pagamento para o último dia da competência (valores intactos)."""
    pend = listar_pagamentos_a_corrigir()
    if ids_ajuste is not None:
        pend = [p for p in pend if p['id_ajuste'] in set(ids_ajuste)]
    conn = conectar()
    qtd = 0
    try:
        for p in pend:
            conn.execute("UPDATE ajustes SET data = ?, motivo = ? WHERE id = ?",
                         (p['data_nova'], _motivo_pagamento(p['ano_mes'], p['data_pagamento']), p['id_ajuste']))
            qtd += 1
        conn.commit()
        return True, qtd
    except Exception:
        return False, qtd
    finally:
        conn.close()

def pagar_horas_extras_mes(id_funcionario, ano_mes, data_pagamento):
    """Baixa todo o saldo positivo do mês: registra o fechamento (com a data de
    pagamento) e um ajuste negativo na data do pagamento, para essas horas
    deixarem de compor o banco de horas. Retorna (sucesso, mensagem)."""
    horas = obter_saldo_mes(id_funcionario, ano_mes)
    if horas <= 0:
        return False, "O mês não tem saldo positivo de horas extras para pagar."
    ano, mes = ano_mes.split('-')
    # O ajuste fica datado no ÚLTIMO DIA DA COMPETÊNCIA, para o mês das horas fechar em 0,00 nos relatórios.
    # A data real do pagamento fica no fechamento e no motivo.
    data_ajuste = _ultimo_dia_competencia(ano_mes)
    motivo = _motivo_pagamento(ano_mes, data_pagamento)
    conn = conectar()
    try:
        # Fechamento primeiro: a restrição UNIQUE impede pagar o mês duas vezes.
        conn.execute(
            "INSERT INTO fechamentos (id_funcionario, ano_mes, tipo, horas, data_pagamento) "
            "VALUES (?, ?, 'PAGAMENTO', ?, ?)",
            (id_funcionario, ano_mes, horas, data_pagamento))
    except sqlite3.IntegrityError:
        conn.close()
        return False, "Este mês já está fechado para o funcionário."
    except Exception as e:
        conn.close()
        return False, "Erro ao registrar o pagamento."
    try:
        conn.execute(
            "INSERT INTO ajustes (data, id_funcionario, valor_decimal, motivo) VALUES (?, ?, ?, ?)",
            (data_ajuste, id_funcionario, -horas, motivo))
        conn.commit()
        return True, f"{horas:.2f} h pagas em {data_pagamento} e baixadas do banco de horas."
    except Exception as e:
        # Desfaz o fechamento para não deixar o mês marcado sem a baixa.
        try:
            conn.execute("DELETE FROM fechamentos WHERE id_funcionario = ? AND ano_mes = ?",
                        (id_funcionario, ano_mes))
        except Exception:
            pass
        return False, "Erro ao registrar a baixa das horas."
    finally:
        conn.close()

# ============= FUNÇÕES DE EXTRATO =============

def obter_extrato_funcionario(id_funcionario, data_inicio=None, data_fim=None):
    """Obtém o extrato de um funcionário, opcionalmente filtrado por data."""
    if data_inicio and data_fim:
        query = """
            SELECT data as Data, saldo_decimal as Movimentacao, 'Registro Diário' as Tipo, entrada || ' às ' || saida as Detalhe
            FROM registros
            WHERE id_funcionario = ? AND data BETWEEN ? AND ?
            UNION ALL
            SELECT data as Data, valor_decimal as Movimentacao, 'Ajuste/Saque' as Tipo, motivo as Detalhe
            FROM ajustes
            WHERE id_funcionario = ? AND data BETWEEN ? AND ?
            ORDER BY Data ASC
        """
        return _query_df(query, (id_funcionario, data_inicio, data_fim, id_funcionario, data_inicio, data_fim))
    else:
        query = """
            SELECT data as Data, saldo_decimal as Movimentacao, 'Registro Diário' as Tipo, entrada || ' às ' || saida as Detalhe
            FROM registros
            WHERE id_funcionario = ?
            UNION ALL
            SELECT data as Data, valor_decimal as Movimentacao, 'Ajuste/Saque' as Tipo, motivo as Detalhe
            FROM ajustes
            WHERE id_funcionario = ?
            ORDER BY Data ASC
        """
        return _query_df(query, (id_funcionario, id_funcionario))

def listar_meses_disponiveis():
    """Retorna a lista de competências (ano, mês) com algum registro ou ajuste
    lançado, da mais recente para a mais antiga, sempre incluindo o mês atual."""
    query = """
        SELECT DISTINCT strftime('%Y-%m', data) as competencia FROM registros
        UNION
        SELECT DISTINCT strftime('%Y-%m', data) as competencia FROM ajustes
    """
    df = _query_df(query)

    competencias = set(df['competencia'].dropna().tolist())
    competencias.add(datetime.now().strftime('%Y-%m'))

    meses = []
    for comp in competencias:
        ano, mes = comp.split('-')
        meses.append((int(ano), int(mes)))

    meses.sort(reverse=True)
    return meses

def obter_saldo_atual(id_funcionario):
    """Obtém o saldo atual (acumulado) de um funcionário."""
    conn = conectar()

    query = """
        SELECT COALESCE(SUM(movimentacao), 0.0) as saldo
        FROM (
            SELECT saldo_decimal as movimentacao FROM registros WHERE id_funcionario = ?
            UNION ALL
            SELECT valor_decimal as movimentacao FROM ajustes WHERE id_funcionario = ?
        )
    """

    cursor = conn.execute(query, (id_funcionario, id_funcionario))
    saldo = cursor.fetchone()[0]
    conn.close()
    return round(saldo, 2)

# ============= FUNÇÕES DE FERIADOS =============

def verificar_feriado(data_str):
    """Verifica se uma data é feriado."""
    conn = conectar()
    cursor = conn.execute("SELECT * FROM feriados WHERE data = ?", (data_str,))
    feriado = cursor.fetchone()
    conn.close()
    return feriado is not None

@_cache_data(ttl=30)
def listar_feriados():
    """Lista todos os feriados cadastrados. Cacheado por 30s (invalidado
    explicitamente ao adicionar/remover feriado)."""
    return _query_df("SELECT * FROM feriados ORDER BY data")

def adicionar_feriado(data, descricao):
    """Adiciona um novo feriado."""
    conn = conectar()
    try:
        conn.execute("INSERT INTO feriados (data, descricao) VALUES (?, ?)", (data, descricao))
        conn.commit()
        _limpar_cache(listar_feriados)
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()

def remover_feriado(data):
    """Remove um feriado."""
    conn = conectar()
    try:
        conn.execute("DELETE FROM feriados WHERE data = ?", (data,))
        conn.commit()
        _limpar_cache(listar_feriados)
        return True
    except Exception as e:
        return False
    finally:
        conn.close()

# ============= BACKUP COMPLETO (ADMIN) =============

def obter_backup_completo():
    """Retorna um dicionário {nome_tabela: DataFrame} com o conteúdo bruto e
    completo de todas as tabelas do banco (Turso), para uso em backups feitos
    pelo administrador. Não é cacheado (deve sempre refletir o estado real no
    momento em que o backup é gerado)."""
    return {
        "usuarios": _query_df("SELECT * FROM usuarios ORDER BY id"),
        "funcionarios": _query_df("SELECT * FROM funcionarios ORDER BY id"),
        "registros": _query_df("SELECT * FROM registros ORDER BY data, id_funcionario"),
        "ajustes": _query_df("SELECT * FROM ajustes ORDER BY data, id_funcionario"),
        "fechamentos": _query_df("SELECT * FROM fechamentos ORDER BY ano_mes, id_funcionario"),
        "vigencias": _query_df("SELECT * FROM vigencias ORDER BY id_funcionario, inicio"),
        "feriados": _query_df("SELECT * FROM feriados ORDER BY data"),
    }

# Feriados de 2026 aplicáveis à cidade do Rio de Janeiro (nacionais + estaduais
# RJ + municipais Rio de Janeiro). Pesquisado em 10/09/2026. Esta lista é apenas
# uma pré-configuração inicial: pode ser livremente editada, complementada
# (ex.: anos seguintes) ou corrigida na aba Configurações > Feriados.
FERIADOS_RJ_2026 = [
    ("2026-01-01", "Confraternização Universal (Nacional)"),
    ("2026-01-20", "Dia de São Sebastião (Municipal - Rio de Janeiro)"),
    ("2026-02-16", "Carnaval - Segunda-feira (Ponto Facultativo)"),
    ("2026-02-17", "Carnaval (Nacional)"),
    ("2026-04-03", "Sexta-feira Santa (Nacional)"),
    ("2026-04-21", "Tiradentes (Nacional)"),
    ("2026-04-23", "Dia de São Jorge (Estadual - RJ / Municipal - Rio de Janeiro)"),
    ("2026-05-01", "Dia do Trabalho (Nacional)"),
    ("2026-06-04", "Corpus Christi (Ponto Facultativo Nacional)"),
    ("2026-09-07", "Independência do Brasil (Nacional)"),
    ("2026-10-12", "Nossa Senhora Aparecida (Nacional)"),
    ("2026-11-02", "Finados (Nacional)"),
    ("2026-11-15", "Proclamação da República (Nacional)"),
    ("2026-11-20", "Dia Nacional de Zumbi e da Consciência Negra (Nacional)"),
    ("2026-12-25", "Natal (Nacional)"),
]

def seed_feriados_padrao():
    """Pré-popula a tabela de feriados com o calendário do Rio de Janeiro para
    2026, apenas se ainda não houver nenhum feriado cadastrado. Não sobrescreve
    nem duplica feriados já existentes/editados pelo usuário."""
    conn = conectar()
    c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM feriados")
    ja_tem_feriados = c.fetchone()[0] > 0
    conn.close()

    if ja_tem_feriados:
        return

    for data_feriado, descricao in FERIADOS_RJ_2026:
        adicionar_feriado(data_feriado, descricao)
