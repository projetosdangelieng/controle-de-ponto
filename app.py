import streamlit as st
import database as db
import regras as rg
import utils as ut
import importlib
from datetime import date, timedelta
import pandas as pd

# Após um deploy, o Streamlit Cloud pode continuar com versões antigas de
# regras.py / database.py em memória enquanto roda o app.py novo. Se faltar
# algo novo, recarrega o módulo do disco em vez de quebrar a tela.
if not hasattr(rg, "dia_sem_expediente"):
    rg = importlib.reload(rg)
if "compensacao" not in db.registrar_saida.__code__.co_varnames:
    db = importlib.reload(db)

# Meses em português para exibição amigável nos filtros
NOMES_MESES = {
    1: "Janeiro", 2: "Fevereiro", 3: "Março", 4: "Abril", 5: "Maio", 6: "Junho",
    7: "Julho", 8: "Agosto", 9: "Setembro", 10: "Outubro", 11: "Novembro", 12: "Dezembro"
}

# === CONFIGURAÇÃO DA PÁGINA ===
st.set_page_config(
    page_title="Controle de Ponto",
    layout="wide",
    initial_sidebar_state="expanded"
)

# Inicializar banco de dados
#
# IMPORTANTE: inicializar_banco() faz várias idas ao banco na nuvem (criar
# tabelas, checar migração de colunas, checar/seedar admin e feriados). Como
# o Streamlit reexecuta este arquivo do início a cada clique/interação,
# chamar isso sem cache fazia o app pagar ~9 requisições extras ao Turso em
# TODA tela — a principal causa da lentidão. Com st.cache_resource, a função
# roda de fato uma única vez por instância do app (fica em cache entre
# reruns e entre usuários), e não mais a cada interação.
COLUNAS_FUNCIONARIOS = (
    ("carga_horaria", "REAL NOT NULL DEFAULT 8.0"),
    ("salario", "REAL NOT NULL DEFAULT 0"),
    ("divisor_horas", "REAL"),
    ("ativo", "INTEGER NOT NULL DEFAULT 1"),
)


def _migrar_colunas_funcionarios():
    """Cria as colunas novas da tabela funcionarios se faltarem. Fica aqui no
    app.py (e não só no database.py) para funcionar mesmo que o app esteja
    rodando uma versão antiga do database.py em memória após um deploy."""
    conn = db.conectar()
    cols = [r[1] for r in conn.execute("PRAGMA table_info(funcionarios)").fetchall()]
    for nome, tipo in COLUNAS_FUNCIONARIOS:
        if nome not in cols:
            conn.execute(f"ALTER TABLE funcionarios ADD COLUMN {nome} {tipo}")
    conn.close()
    getattr(db.listar_funcionarios, "clear", lambda: None)()


def _migrar_coluna_compensacao():
    """Cria registros.compensacao se faltar (mesmo motivo de _migrar_colunas_funcionarios)."""
    conn = db.conectar()
    cols = [r[1] for r in conn.execute("PRAGMA table_info(registros)").fetchall()]
    if "compensacao" not in cols:
        conn.execute("ALTER TABLE registros ADD COLUMN compensacao INTEGER DEFAULT 0")
    conn.close()


@st.cache_resource
def _inicializar_banco_uma_vez(versao_schema=7):
    # versao_schema: mude o número ao alterar o banco, para invalidar o cache
    # e forçar a migração mesmo sem reiniciar o app.
    db.inicializar_banco()
    _migrar_colunas_funcionarios()
    _migrar_coluna_compensacao()
    return True


def _listar_funcionarios(incluir_inativos=False):
    """db.listar_funcionarios() garantindo as colunas novas (com valores padrão),
    para nenhuma tela quebrar por coluna ausente. Por padrão traz só os ativos;
    incluir_inativos=True traz também os desligados (relatórios/configurações)."""
    df = db.listar_funcionarios().copy()
    for nome, padrao in (("carga_horaria", 8.0), ("salario", 0.0), ("divisor_horas", None), ("ativo", 1)):
        if nome not in df.columns:
            df[nome] = padrao
    df["ativo"] = df["ativo"].fillna(1).astype(int)
    if not incluir_inativos:
        df = df[df["ativo"] == 1].reset_index(drop=True)
    return df

_inicializar_banco_uma_vez()

def _brl(valor, prefixo="", sufixo=""):
    """Formata um número como moeda brasileira: R$ 1.234,56."""
    txt = f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{prefixo}R$ {txt}{sufixo}"


def _feriados_set():
    """Conjunto de datas de feriados cadastradas ('AAAA-MM-DD')."""
    df_fer = db.listar_feriados()
    return set(df_fer['data'].astype(str).tolist()) if not df_fer.empty else set()


# === SISTEMA DE LOGIN ===
if "usuario_logado" not in st.session_state:
    st.session_state["usuario_logado"] = None
    st.session_state["eh_admin"] = False
    st.session_state["id_funcionario"] = None

if st.session_state["usuario_logado"] is None:
    st.title("🔒 Controle de Ponto - Sistema de Acesso")

    col_login = st.columns([1, 2, 1])[1]

    with col_login:
        st.markdown("### Entre com sua Conta")

        usuario_login = st.text_input("Usuário", key="login_usuario")
        senha_login = st.text_input("Senha", type="password", key="login_senha")

        col_btn = st.columns([1, 1])

        if col_btn[0].button("🔓 Entrar", type="primary", use_container_width=True):
            sucesso, username, eh_admin, id_funcionario = db.autenticar_usuario(usuario_login, senha_login)
            if sucesso and not eh_admin and db.login_bloqueado(id_funcionario):
                st.error("⛔ Acesso bloqueado: o funcionário vinculado a este usuário está desligado. Fale com o administrador.")
            elif sucesso:
                st.session_state["usuario_logado"] = username
                st.session_state["eh_admin"] = eh_admin
                st.session_state["id_funcionario"] = id_funcionario
                st.rerun()
            else:
                st.error("❌ Usuário ou senha incorretos!")

        if col_btn[1].button("ℹ️ Sobre", use_container_width=True):
            st.info("""
            Entre com o usuário e senha cadastrados para você.

            Dúvidas sobre acesso? Fale com o administrador do sistema.
            """)

    st.stop()

# === APLICATIVO PRINCIPAL (Apenas para usuários autenticados) ===

# Header com informações do usuário
col_header = st.columns([3, 1])
col_header[0].title("📊 Controle de Ponto e Banco de Horas")
col_header[1].metric("Usuário Logado", st.session_state["usuario_logado"])

# Sidebar - Navegação
with st.sidebar:
    st.markdown(f"**👤 {st.session_state['usuario_logado']}**")
    if st.session_state["eh_admin"]:
        st.markdown("🔐 *Admin*")

    st.divider()

    if st.session_state["eh_admin"]:
        menu_items = [
            "Lançamento Diário",
            "Ajustes e Saques",
            "Relatórios e Exportação",
            "Configurações",
            "Mudar Senha"
        ]
    else:
        # Usuário de funcionário: acesso restrito apenas ao lançamento do
        # próprio ponto (sem edição/exclusão, sem relatórios/configurações),
        # mas pode sempre trocar a própria senha.
        menu_items = ["Lançamento Diário", "Mudar Senha"]

    if len(menu_items) > 1:
        menu = st.radio("Navegação", menu_items, key="menu_principal")
    else:
        menu = menu_items[0]
        st.markdown("**📋 Lançamento Diário**")

    st.divider()

    if st.button("🚪 Sair", use_container_width=True):
        st.session_state["usuario_logado"] = None
        st.session_state["eh_admin"] = False
        st.session_state["id_funcionario"] = None
        st.rerun()

# === MENU: LANÇAMENTO DIÁRIO ===
if menu == "Lançamento Diário":
    st.header("📋 Registro de Ponto")

    funcionarios_df = _listar_funcionarios()

    if funcionarios_df.empty:
        st.warning("⚠️ Nenhum funcionário cadastrado. Vá para 'Configurações' para adicionar.")
    else:
        eh_admin = st.session_state["eh_admin"]
        id_func_travado = st.session_state.get("id_funcionario")

        col1, col2 = st.columns(2)

        with col1:
            if eh_admin:
                # Admin vinculado: a lista já abre no próprio nome, mas pode trocar.
                ids_lista = [int(x) for x in funcionarios_df['id'].tolist()]
                idx_proprio = ids_lista.index(int(id_func_travado)) if id_func_travado is not None and int(id_func_travado) in ids_lista else 0
                func_selecionado = st.selectbox(
                    "👤 Funcionário",
                    funcionarios_df['nome'].tolist(),
                    index=idx_proprio,
                    key="select_func"
                )
                id_func = int(funcionarios_df.loc[funcionarios_df['nome'] == func_selecionado, 'id'].values[0])
            elif id_func_travado is not None and id_func_travado in funcionarios_df['id'].values:
                id_func = int(id_func_travado)
                func_selecionado = funcionarios_df.loc[funcionarios_df['id'] == id_func, 'nome'].values[0]
                # Nome já selecionado e travado: cada usuário só lança o próprio ponto.
                st.selectbox("👤 Funcionário", [func_selecionado], disabled=True, key="select_func_travado")
            else:
                st.error("❌ Seu usuário não está vinculado a um funcionário. Contate o administrador.")
                st.stop()

        with col2:
            data_registro = st.date_input(
                "📅 Data do Registro",
                rg.hoje_brasilia(),
                max_value=rg.hoje_brasilia(),
                key="data_registro"
            )

        data_str = data_registro.strftime('%Y-%m-%d')
        carga_func = float(db.parametros_na_data(int(id_func), data_str)[0])
        carga_txt = f"{carga_func:g}"

        # Usuários comuns não lançam ponto em sábados, domingos e feriados.
        if not eh_admin:
            dia_bloqueado, motivo_bloqueio = rg.dia_bloqueado_para_usuario(data_str, db.verificar_feriado(data_str))
            if dia_bloqueado:
                st.error(f"🚫 {motivo_bloqueio} Apenas administradores podem lançar ponto em sábados, domingos e feriados.")
                st.stop()

        registro_atual = db.obter_registro_diario(data_str, id_func)
        # Sábado, domingo ou feriado: o administrador pode marcar como compensação.
        sem_expediente = rg.dia_sem_expediente(data_str, db.verificar_feriado(data_str))

        if registro_atual is None:
            # === NENHUM REGISTRO ENCONTRADO ===
            st.info("📝 Nenhum registro encontrado para esta data.")

            if eh_admin:
                tipo_lancamento = st.radio(
                    "Como deseja registrar?",
                    [
                        "🕐 Apenas Entrada (bater o ponto de chegada)",
                        "✅ Ponto Completo (lançar retroativo)",
                        f"❌ Falta Injustificada (-{carga_txt} horas)"
                    ],
                    key="tipo_lanc"
                )
            else:
                # Funcionário comum: só pode bater a própria entrada.
                # Lançamentos retroativos e faltas ficam a critério do administrador.
                tipo_lancamento = "🕐 Apenas Entrada (bater o ponto de chegada)"

            if tipo_lancamento == "🕐 Apenas Entrada (bater o ponto de chegada)":
                if eh_admin:
                    entrada_padrao = pd.to_datetime("08:00").time()
                else:
                    # Usuário comum: já vem com a hora atual de Brasília. A chave
                    # muda a cada minuto para o campo acompanhar o relógio.
                    entrada_padrao = rg.agora_brasilia().time().replace(second=0, microsecond=0)
                chave_ent = "time_ent_unica" if eh_admin else f"time_ent_unica_{entrada_padrao.strftime('%H%M')}"
                entrada = st.time_input("Hora de Entrada", value=entrada_padrao, step=timedelta(minutes=1), key=chave_ent)

                if not eh_admin:
                    st.caption("🕐 A entrada deve ser registrada no horário atual de Brasília (tolerância de até 10 minutos).")

                if st.button("✔️ Registrar Entrada", type="primary"):
                    if eh_admin:
                        ok_hora, msg_hora = rg.validar_horario_nao_futuro(data_str, entrada.strftime('%H:%M'))
                    else:
                        ok_hora, msg_hora = rg.validar_entrada_horario_atual(data_str, entrada.strftime('%H:%M'))
                    if not ok_hora:
                        st.error(f"❌ {msg_hora}")
                    elif db.registrar_entrada(data_str, id_func, entrada.strftime('%H:%M')):
                        st.success("✅ Entrada registrada com sucesso!")
                        st.rerun()
                    else:
                        st.error("❌ Erro ao registrar entrada.")

            elif tipo_lancamento == "✅ Ponto Completo (lançar retroativo)":
                col_ent, col_sai = st.columns(2)

                with col_ent:
                    entrada = st.time_input("🕐 Entrada", value=pd.to_datetime("08:00").time(), step=timedelta(minutes=1), key="time_ent_comp")

                with col_sai:
                    saida = st.time_input("🕑 Saída", value=pd.to_datetime("17:00").time(), step=timedelta(minutes=1), key="time_sai_comp")

                ignorar_almoco = st.checkbox("🍽️ Ignorar desconto automático de almoço", key="chk_almoco_comp")
                compensacao = st.checkbox("🔁 Compensação (contar as horas sem 1,7 / 2x)", key="chk_comp_comp",
                                          help="Marque quando o sábado, domingo ou feriado foi trabalhado para compensar horas. As horas contam 1x, sem multiplicador.") if sem_expediente else False

                if ignorar_almoco:
                    senha_digitada = st.text_input("Senha (obrigatória para ignorar almoço)", type="password", key="senha_comp")
                else:
                    senha_digitada = ""

                if st.button("💾 Salvar Ponto Completo", type="primary"):
                    ok_hora, msg_hora = rg.validar_horario_nao_futuro(
                        data_str, entrada.strftime('%H:%M'), saida.strftime('%H:%M')
                    )
                    if not ok_hora:
                        st.error(f"❌ {msg_hora}")
                    elif ignorar_almoco and not db.autenticar_usuario(st.session_state["usuario_logado"], senha_digitada)[0]:
                        st.error("❌ Senha incorreta! Informe a sua senha para ignorar o desconto de almoço.")
                    else:
                        is_feriado = db.verificar_feriado(data_str)
                        ent_str = entrada.strftime('%H:%M')
                        sai_str = saida.strftime('%H:%M')
                        saldo, desc_almoco = rg.calcular_saldo(ent_str, sai_str, data_str, is_feriado, ignorar_almoco, carga_func,
                                                               compensacao)
                        if db.registrar_ponto(data_str, id_func, ent_str, sai_str, saldo, desc_almoco, False,
                                              compensacao):
                            st.success(f"✅ Salvo! Saldo: {saldo} horas")
                            st.rerun()
                        else:
                            st.error("❌ Erro ao salvar.")

            elif tipo_lancamento == f"❌ Falta Injustificada (-{carga_txt} horas)":
                st.warning(f"⚠️ Esta ação registrará uma falta injustificada (-{carga_txt} horas).")

                if st.button("Confirmar Falta", type="primary"):
                    if db.registrar_ponto(data_str, id_func, "", "", -carga_func, False, True):
                        st.success("✅ Falta registrada!")
                        st.rerun()
                    else:
                        st.error("❌ Erro ao registrar falta.")

        else:
            # === REGISTRO EXISTENTE ===
            entrada_bd, saida_bd, falta_bd, comp_bd = registro_atual

            if falta_bd:
                st.error("❌ Falta injustificada registrada para esta data.")
            elif saida_bd != "":
                st.success(f"✅ Ponto finalizado! (Entrada: {entrada_bd} | Saída: {saida_bd})"
                           + (" · 🔁 Compensação (sem multiplicador)" if comp_bd else ""))
            else:
                st.warning(f"🕒 Entrada registrada às {entrada_bd}. Aguardando finalização...")

                if eh_admin:
                    saida_padrao = pd.to_datetime("17:00").time()
                    chave_sai = "time_saida_fechamento"
                else:
                    # Usuário comum: já vem com a hora atual de Brasília (pode ajustar,
                    # mas não para horário futuro).
                    saida_padrao = rg.agora_brasilia().time().replace(second=0, microsecond=0)
                    chave_sai = f"time_saida_fechamento_{saida_padrao.strftime('%H%M')}"
                saida = st.time_input("🕑 Hora de Saída", value=saida_padrao, step=timedelta(minutes=1), key=chave_sai)
                if not eh_admin:
                    st.caption("🕐 Preenchido com o horário atual de Brasília. Não é permitido horário futuro.")

                if eh_admin:
                    ignorar_almoco = st.checkbox("🍽️ Ignorar desconto de almoço", key="chk_almoco_fechamento")
                    compensacao = st.checkbox("🔁 Compensação (contar as horas sem 1,7 / 2x)", value=bool(comp_bd), key="chk_comp_fechamento",
                                              help="Marque quando o sábado, domingo ou feriado foi trabalhado para compensar horas. As horas contam 1x, sem multiplicador.") if sem_expediente else False
                else:
                    compensacao = False
                    # Apenas administradores podem ignorar o desconto de almoço.
                    ignorar_almoco = False

                if ignorar_almoco:
                    senha_digitada = st.text_input("Senha (obrigatória)", type="password", key="senha_fechamento")
                else:
                    senha_digitada = ""

                if st.button("✔️ Registrar Saída", type="primary"):
                    ok_hora, msg_hora = rg.validar_horario_nao_futuro(data_str, saida.strftime('%H:%M'))
                    if not ok_hora:
                        st.error(f"❌ {msg_hora}")
                    elif ignorar_almoco and not db.autenticar_usuario(st.session_state["usuario_logado"], senha_digitada)[0]:
                        st.error("❌ Senha incorreta! Informe a sua senha para ignorar o desconto de almoço.")
                    else:
                        is_feriado = db.verificar_feriado(data_str)
                        sai_str = saida.strftime('%H:%M')
                        saldo, desc_almoco = rg.calcular_saldo(entrada_bd, sai_str, data_str, is_feriado, ignorar_almoco, carga_func,
                                                               compensacao)

                        if db.registrar_saida(data_str, id_func, sai_str, saldo, desc_almoco, compensacao):
                            st.success(f"✅ Ponto fechado! Saldo: {saldo} horas")
                            st.rerun()
                        else:
                            st.error("❌ Erro ao registrar saída.")

            # === EDIÇÃO / CORREÇÃO (somente administrador) ===
            if eh_admin:
                with st.expander("✏️ Corrigir ou Excluir Lançamento"):
                    st.info("Utilize as opções abaixo para alterar horários ou excluir o registro.")

                    try:
                        def_ent = pd.to_datetime(entrada_bd).time() if entrada_bd else pd.to_datetime("08:00").time()
                    except:
                        def_ent = pd.to_datetime("08:00").time()

                    try:
                        def_sai = pd.to_datetime(saida_bd).time() if saida_bd else pd.to_datetime("17:00").time()
                    except:
                        def_sai = pd.to_datetime("17:00").time()

                    col_edit1, col_edit2 = st.columns(2)

                    with col_edit1:
                        nova_entrada = st.time_input("Corrigir Entrada", value=def_ent, step=timedelta(minutes=1), key="edit_ent")

                    with col_edit2:
                        nova_saida = st.time_input("Corrigir Saída", value=def_sai, step=timedelta(minutes=1), key="edit_sai")

                    nova_falta = st.checkbox(f"Converter em Falta Injustificada (-{carga_txt}h)", value=bool(falta_bd), key="edit_falta")
                    ign_almoco_edit = st.checkbox("Ignorar almoço na correção", key="edit_almoco")
                    comp_edit = st.checkbox("🔁 Compensação (contar as horas sem 1,7 / 2x)", value=bool(comp_bd), key="edit_comp",
                                            help="Marque quando o sábado, domingo ou feriado foi trabalhado para compensar horas. As horas contam 1x, sem multiplicador.") if sem_expediente else False

                    st.divider()
                    st.markdown("**🔐 Confirmação de Segurança**")
                    senha_edit = st.text_input("Senha de autorização", type="password", key="senha_edit_global")

                    col_btn1, col_btn2 = st.columns(2)

                    if col_btn1.button("💾 Salvar Correção", type="primary", use_container_width=True):
                        # Verificação simplificada (em produção, usar bcrypt)
                        ok_hora, msg_hora = (True, "") if nova_falta else rg.validar_horario_nao_futuro(
                            data_str, nova_entrada.strftime('%H:%M'), nova_saida.strftime('%H:%M')
                        )
                        if not ok_hora:
                            st.error(f"❌ {msg_hora}")
                        else:
                            if nova_falta:
                                saldo_edit, desc_almoco_edit = -carga_func, False
                                ent_edit, sai_edit = "", ""
                            else:
                                is_feriado = db.verificar_feriado(data_str)
                                ent_edit = nova_entrada.strftime('%H:%M')
                                sai_edit = nova_saida.strftime('%H:%M')
                                saldo_edit, desc_almoco_edit = rg.calcular_saldo(ent_edit, sai_edit, data_str, is_feriado, ign_almoco_edit, carga_func,
                                                                                 comp_edit)

                            if db.atualizar_ponto_completo(data_str, id_func, ent_edit, sai_edit, saldo_edit, desc_almoco_edit, nova_falta,
                                                           comp_edit and not nova_falta):
                                st.success("✅ Registro corrigido!")
                                st.rerun()
                            else:
                                st.error("❌ Erro ao corrigir.")

                    if col_btn2.button("🗑️ Excluir Registro", type="secondary", use_container_width=True):
                        if db.excluir_ponto(data_str, id_func):
                            st.success("✅ Registro apagado!")
                            st.rerun()
                        else:
                            st.error("❌ Erro ao excluir.")

# === MENU: AJUSTES E SAQUES ===
elif menu == "Ajustes e Saques":
    st.header("💰 Ajustes Manuais e Saques")
    st.info("Use esta tela para abater horas pagas ou adicionar saldos iniciais.")

    funcionarios_df = _listar_funcionarios()

    if funcionarios_df.empty:
        st.warning("⚠️ Cadastre funcionários primeiro.")
    else:
        col1, col2 = st.columns(2)

        with col1:
            func_ajuste = st.selectbox("👤 Funcionário", funcionarios_df['nome'].tolist(), key="select_ajuste")

        with col2:
            data_ajuste = st.date_input("📅 Data", rg.hoje_brasilia(), key="data_ajuste")

        valor_ajuste = st.number_input(
            "💵 Valor em Horas (negativo para debitar, positivo para creditar)",
            value=0.0,
            step=0.5,
            format="%.2f"
        )

        motivo = st.text_input("📝 Motivo", placeholder="Ex: Pagamento Competência")

        if st.button("✔️ Lançar Ajuste", type="primary", use_container_width=True):
            if valor_ajuste == 0:
                st.warning("⚠️ O valor não pode ser zero.")
            elif not motivo.strip():
                st.warning("⚠️ Informe um motivo.")
            else:
                id_func = int(funcionarios_df.loc[funcionarios_df['nome'] == func_ajuste, 'id'].values[0])
                if db.registrar_ajuste(data_ajuste.strftime('%Y-%m-%d'), id_func, valor_ajuste, motivo):
                    st.success("✅ Ajuste registrado!")
                else:
                    st.error("❌ Erro ao registrar ajuste.")

        # === ADMINISTRAÇÃO DE AJUSTES (somente administrador) ===
        if st.session_state["eh_admin"]:
            st.divider()
            st.subheader("🛠️ Corrigir ou Excluir Ajustes (Administrador)")
            id_func_adm = int(funcionarios_df.loc[funcionarios_df['nome'] == func_ajuste, 'id'].values[0])
            ajustes_df = db.listar_ajustes_funcionario(id_func_adm)

            if ajustes_df.empty:
                st.info("Nenhum ajuste lançado para este funcionário.")
            else:
                opcoes_aj = {
                    f"{row['data']} | {float(row['valor_decimal']):+.2f} h | {row['motivo']} (id {int(row['id'])})": int(row['id'])
                    for _, row in ajustes_df.iterrows()
                }
                escolha_aj = st.selectbox("Ajuste", list(opcoes_aj.keys()), key="ajuste_admin_sel")
                id_aj = opcoes_aj[escolha_aj]
                reg_aj = ajustes_df[ajustes_df['id'] == id_aj].iloc[0]

                with st.expander("✏️ Editar este ajuste"):
                    ed_data = st.date_input("📅 Data", value=date.fromisoformat(str(reg_aj['data'])[:10]), key="ed_aj_data")
                    ed_valor = st.number_input("💵 Valor em Horas", value=float(reg_aj['valor_decimal']),
                                               step=0.5, format="%.2f", key="ed_aj_valor")
                    ed_motivo = st.text_input("📝 Motivo", value=str(reg_aj['motivo']), key="ed_aj_motivo")
                    if st.button("💾 Salvar Alteração", key="btn_ed_aj"):
                        if ed_valor == 0:
                            st.warning("⚠️ O valor não pode ser zero.")
                        elif not ed_motivo.strip():
                            st.warning("⚠️ Informe um motivo.")
                        elif db.atualizar_ajuste(id_aj, ed_data.strftime('%Y-%m-%d'), ed_valor, ed_motivo.strip()):
                            st.success("✅ Ajuste corrigido!")
                            st.rerun()
                        else:
                            st.error("❌ Erro ao corrigir ajuste.")

                confirma_del = st.checkbox("Confirmo a exclusão deste ajuste (não tem como desfazer)", key="conf_del_aj")
                if st.button("🗑️ Excluir este ajuste", type="secondary", disabled=not confirma_del, key="btn_del_aj"):
                    if db.excluir_ajuste(id_aj):
                        st.success("✅ Ajuste excluído!")
                        st.rerun()
                    else:
                        st.error("❌ Erro ao excluir ajuste.")

        # === FECHAMENTO DO MÊS EM LOTE (somente administrador) ===
        if st.session_state["eh_admin"]:
            st.divider()
            st.subheader("🗓️ Fechamento do Mês (Administrador)")

            # Resultado da última operação (mostrado após o rerun)
            for ok_m, txt_m in st.session_state.pop("fech_msgs", []):
                (st.success if ok_m else st.error)(txt_m)

            meses_fech = db.listar_meses_disponiveis()
            opcoes_fech = [f"{NOMES_MESES[m]}/{y}" for (y, m) in meses_fech]
            mes_fech = st.selectbox("🗓️ Mês de análise", opcoes_fech, key="fech_mes")
            ano_f, mes_f = meses_fech[opcoes_fech.index(mes_fech)]
            ano_mes_f = f"{ano_f:04d}-{mes_f:02d}"

            saldos_mes = db.obter_saldos_mes(ano_mes_f)
            fechs_mes = db.listar_fechamentos_mes(ano_mes_f)

            # Dias úteis sem registro (total ou parcial) de cada funcionário no mês.
            # Conta até ontem (o dia de hoje ainda está em andamento) e a partir do
            # primeiro lançamento do funcionário (não cobra antes de ele começar).
            registros_mes = db.listar_registros_mes(ano_mes_f)
            primeiros = db.primeiro_registro_por_funcionario()
            feriados_f = _feriados_set()
            ontem_f = rg.hoje_brasilia() - timedelta(days=1)
            pendencias = {}
            for _, fr in funcionarios_df.iterrows():
                fid = int(fr['id'])
                ini = primeiros.get(fid)
                ini = date.fromisoformat(ini) if ini else None
                if ini is None:
                    continue  # nunca lançou ponto: nada a cobrar
                pend = rg.dias_sem_registro(ano_f, mes_f, registros_mes.get(fid, {}),
                                            feriados_f, inicio=ini, ate=ontem_f)
                if pend:
                    pendencias[fr['nome']] = pend

            linhas_fech = []
            abertos = []
            no_banco = []
            ids_por_nome = {}
            for _, fr in funcionarios_df.iterrows():
                fid = int(fr['id'])
                ids_por_nome[fr['nome']] = fid
                fch = fechs_mes.get(fid)
                if fch is None:
                    situacao = "Em aberto"
                    abertos.append(fr['nome'])
                elif fch['tipo'] == 'BANCO':
                    situacao = "🏦 No banco de horas"
                    no_banco.append(fr['nome'])
                else:
                    situacao = f"💵 Pago em {fch['data_pagamento']}"
                linhas_fech.append({
                    "Funcionário": fr['nome'],
                    "Saldo do mês (h)": round(float(saldos_mes.get(fid, 0.0)), 2),
                    "Dias sem registro": len(pendencias.get(fr['nome'], [])),
                    "Situação": situacao,
                })
            st.dataframe(linhas_fech, use_container_width=True, hide_index=True)

            if pendencias:
                total_pend = sum(len(v) for v in pendencias.values())
                st.warning(
                    f"⚠️ {len(pendencias)} funcionário(s) com {total_pend} dia(s) útil(eis) sem registro "
                    f"completo em {mes_fech}. Confira antes de fechar o mês "
                    "(sábados, domingos e feriados cadastrados não entram).")
                dias_sem = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]
                for nome_p, dias_p in pendencias.items():
                    with st.expander(f"🔎 {nome_p}: {len(dias_p)} dia(s)"):
                        st.dataframe(
                            [{"Data": d[8:10] + "/" + d[5:7] + "/" + d[:4],
                              "Dia": dias_sem[date.fromisoformat(d).weekday()],
                              "Pendência": tipo}
                             for d, tipo in dias_p],
                            use_container_width=True, hide_index=True)
                st.caption("Para corrigir, use o Lançamento Diário na data indicada "
                           "(ponto completo, saída ou falta injustificada).")
            else:
                st.success(f"✅ Nenhum dia útil sem registro em {mes_fech}.")

            if not abertos:
                st.info("Todos os funcionários já estão fechados neste mês.")
            else:
                sel_todos = st.checkbox("Selecionar todos os funcionários em aberto",
                                        key=f"fech_todos_{ano_mes_f}")
                if sel_todos:
                    selecionados = list(abertos)
                    st.caption(f"{len(selecionados)} funcionário(s) selecionado(s).")
                else:
                    selecionados = st.multiselect("Funcionários", abertos, key=f"fech_sel_{ano_mes_f}")

                sel_pend = [n for n in selecionados if n in pendencias]
                if sel_pend:
                    st.error("⚠️ Entre os selecionados há dias sem registro: "
                             + ", ".join(f"{n} ({len(pendencias[n])})" for n in sel_pend)
                             + ". Fechar assim pode deixar o saldo do mês incompleto.")
                confirma_fech = st.checkbox(
                    "Confirmo o fechamento deste mês para os selecionados (não há estorno automático)",
                    key=f"conf_fech_{ano_mes_f}")
                pode_fechar = confirma_fech and len(selecionados) > 0
                col_banco, col_pag = st.columns(2)

                with col_banco:
                    st.markdown("**🏦 Banco de Horas**")
                    st.caption("Transfere o saldo do mês dos selecionados para o banco de horas total.")
                    if st.button("Transferir para o Banco", key="btn_fech_banco",
                                 disabled=not pode_fechar, use_container_width=True):
                        msgs = []
                        for nome_f in selecionados:
                            ok_f, msg_f = db.transferir_mes_para_banco(ids_por_nome[nome_f], ano_mes_f)
                            msgs.append((ok_f, f"{nome_f}: {msg_f}"))
                        st.session_state["fech_msgs"] = msgs
                        st.rerun()

                with col_pag:
                    st.markdown("**💵 Pagamento de Horas Extras**")
                    st.caption("Baixa as horas extras positivas do mês dos selecionados; "
                               "quem não tem saldo positivo é ignorado.")
                    data_pag = st.date_input("📅 Data do pagamento", rg.hoje_brasilia(), key="fech_data_pag")
                    if st.button("Pagar Horas Extras", key="btn_fech_pag", type="primary",
                                 disabled=not pode_fechar, use_container_width=True):
                        msgs = []
                        for nome_f in selecionados:
                            ok_f, msg_f = db.pagar_horas_extras_mes(
                                ids_por_nome[nome_f], ano_mes_f, data_pag.strftime('%Y-%m-%d'))
                            msgs.append((ok_f, f"{nome_f}: {msg_f}"))
                        st.session_state["fech_msgs"] = msgs
                        st.rerun()

            if no_banco:
                with st.expander("↩️ Desfazer transferência ao banco de horas"):
                    st.caption("Remove só a marcação de transferido ao banco; nenhum valor de horas é alterado. "
                               "Pagamentos de horas extras não são desfeitos aqui.")
                    sel_desfazer = st.multiselect("Funcionários", no_banco, key=f"desf_sel_{ano_mes_f}")
                    conf_desf = st.checkbox("Confirmo desfazer a transferência ao banco dos selecionados",
                                            key=f"desf_conf_{ano_mes_f}")
                    if st.button("↩️ Desfazer transferência", key="btn_desf_banco",
                                 disabled=not (conf_desf and len(sel_desfazer) > 0)):
                        msgs = []
                        for nome_f in sel_desfazer:
                            ok_f, msg_f = db.desfazer_transferencia_banco(ids_por_nome[nome_f], ano_mes_f)
                            msgs.append((ok_f, f"{nome_f}: {msg_f}"))
                        st.session_state["fech_msgs"] = msgs
                        st.rerun()

            pend_pag = db.listar_pagamentos_a_corrigir()
            if pend_pag:
                with st.expander(f"🛠️ Corrigir data de pagamentos já feitos ({len(pend_pag)})"):
                    st.caption("Estes pagamentos foram datados no dia do pagamento, o que faz o mês seguinte aparecer negativo. "
                               "A correção move o ajuste para o último dia do mês das horas (o mês fecha em 0,00). "
                               "Os valores de horas não mudam; a data real do pagamento fica no motivo.")
                    st.dataframe([{"Funcionário": p["nome"], "Competência": p["ano_mes"][5:7] + "/" + p["ano_mes"][:4],
                                   "Horas": p["horas"],
                                   "Data atual do ajuste": p["data_atual"][8:10] + "/" + p["data_atual"][5:7] + "/" + p["data_atual"][:4],
                                   "Nova data": p["data_nova"][8:10] + "/" + p["data_nova"][5:7] + "/" + p["data_nova"][:4]}
                                  for p in pend_pag], use_container_width=True, hide_index=True)
                    conf_corr = st.checkbox("Confirmo corrigir a data destes pagamentos", key="conf_corr_pag")
                    if st.button("🛠️ Corrigir datas", key="btn_corr_pag", disabled=not conf_corr):
                        ok_c, qtd_c = db.corrigir_datas_pagamentos()
                        st.session_state["fech_msgs"] = [(ok_c, f"{qtd_c} pagamento(s) com a data corrigida." if ok_c else "Erro ao corrigir as datas.")]
                        st.rerun()

# === MENU: RELATÓRIOS E EXPORTAÇÃO ===
elif menu == "Relatórios e Exportação":
    st.header("📊 Relatórios e Exportação")

    # Inclui desligados: o histórico de horas deles continua nos relatórios.
    funcionarios_df = _listar_funcionarios(incluir_inativos=True)

    if not funcionarios_df.empty:
        # === FILTROS ===
        col_filt1, col_filt2, col_filt3 = st.columns(3)

        with col_filt1:
            func_relatorio = st.selectbox(
                "👤 Selecione o Funcionário",
                ["📋 Todos"] + funcionarios_df['nome'].tolist(),
                key="rel_func"
            )

        with col_filt2:
            filtro_tipo = st.radio(
                "📅 Tipo de Filtro",
                ["Total Geral", "Selecionar Mês", "Range Customizado"],
                index=1,
                horizontal=True,
                key="filtro_tipo"
            )

        if filtro_tipo == "Total Geral":
            # Soma de todos os meses: do mês mais antigo com lançamento até o mais recente.
            meses_total = db.listar_meses_disponiveis()
            ano_ini, mes_ini = meses_total[-1]
            ano_fim, mes_fim = meses_total[0]
            data_inicio = date(ano_ini, mes_ini, 1)
            if mes_fim == 12:
                data_fim = date(ano_fim + 1, 1, 1) - timedelta(days=1)
            else:
                data_fim = date(ano_fim, mes_fim + 1, 1) - timedelta(days=1)

            with col_filt3:
                st.caption(f"📆 Todos os meses: {NOMES_MESES[mes_ini]}/{ano_ini} a {NOMES_MESES[mes_fim]}/{ano_fim}")

        elif filtro_tipo == "Selecionar Mês":
            meses_disponiveis = db.listar_meses_disponiveis()
            opcoes_mes = [f"{NOMES_MESES[m]}/{y}" for (y, m) in meses_disponiveis]

            with col_filt3:
                mes_escolhido = st.selectbox("🗓️ Mês", opcoes_mes, index=0, key="mes_escolhido")

            idx_escolhido = opcoes_mes.index(mes_escolhido)
            ano_sel, mes_sel = meses_disponiveis[idx_escolhido]

            data_inicio = date(ano_sel, mes_sel, 1)
            if mes_sel == 12:
                data_fim = date(ano_sel + 1, 1, 1) - timedelta(days=1)
            else:
                data_fim = date(ano_sel, mes_sel + 1, 1) - timedelta(days=1)
        else:
            col_data1, col_data2 = st.columns(2)
            with col_data1:
                data_inicio = st.date_input("📅 De:", rg.hoje_brasilia() - timedelta(days=30), key="data_ini")
            with col_data2:
                data_fim = st.date_input("📅 Até:", rg.hoje_brasilia(), key="data_fim")

        data_inicio_str = data_inicio.strftime('%Y-%m-%d')
        data_fim_str = data_fim.strftime('%Y-%m-%d')

        st.divider()

        # === EXIBIÇÃO DE DADOS ===
        if func_relatorio == "📋 Todos":
            # Relatório consolidado
            st.subheader("🔄 Relatório Consolidado")

            dict_funcionarios = {}
            for _, row in funcionarios_df.iterrows():
                df_extrato = db.obter_extrato_funcionario(row['id'], data_inicio_str, data_fim_str)
                if not df_extrato.empty:
                    dict_funcionarios[row['nome']] = df_extrato

            if dict_funcionarios:
                # Tabela resumida
                ver_valores = st.session_state["eh_admin"]  # salário só aparece para administradores
                feriados_rel = _feriados_set() if ver_valores else set()
                valores_totais = {}

                resumo_data = []
                for func_nome, df_ext in dict_funcionarios.items():
                    saldo = df_ext['Movimentacao'].sum()
                    linha_resumo = {
                        "Funcionário": func_nome,
                        "Saldo Total (h)": round(saldo, 2),
                        "Movimentações": len(df_ext)
                    }
                    if ver_valores:
                        vig_todas = db.listar_todas_vigencias()
                        rf = funcionarios_df.loc[funcionarios_df['nome'] == func_nome].iloc[0]
                        total_rs = sum(rg.valores_por_movimento(
                            df_ext['Data'], df_ext['Movimentacao'],
                            rf['salario'], rf['carga_horaria'], rf['divisor_horas'], feriados_rel,
                            vig_todas.get(int(rf['id']))))
                        valores_totais[func_nome] = round(total_rs, 2)
                        linha_resumo["Valor (R$)"] = round(total_rs, 2)
                    resumo_data.append(linha_resumo)

                df_resumo = pd.DataFrame(resumo_data)
                cfg_resumo = {"Valor (R$)": st.column_config.NumberColumn(format="R$ %.2f")} if ver_valores else None
                st.dataframe(df_resumo, use_container_width=True, hide_index=True, column_config=cfg_resumo)
                if ver_valores:
                    st.caption("💵 Cada lançamento é valorizado pelo valor da hora do mês da sua data. "
                               "Funcionários sem salário cadastrado aparecem com R$ 0,00.")

                # Botão para exportar consolidado
                dados_excel, nome_excel = ut.exportar_relatorio_consolidado_excel(dict_funcionarios, valores_totais if ver_valores else None)
                st.download_button(
                    label="📥 Baixar Relatório Consolidado (Excel)",
                    data=dados_excel,
                    file_name=nome_excel,
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    type="primary"
                )
            else:
                st.info("ℹ️ Nenhum registro encontrado para o período.")

        else:
            # Relatório individual
            st.subheader(f"📋 Extrato - {func_relatorio}")

            id_func_rel = int(funcionarios_df.loc[funcionarios_df['nome'] == func_relatorio, 'id'].values[0])
            df_extrato = db.obter_extrato_funcionario(id_func_rel, data_inicio_str, data_fim_str)

            if not df_extrato.empty:
                df_extrato_display = df_extrato.copy()
                df_extrato_display['Saldo Acumulado'] = df_extrato_display['Movimentacao'].cumsum()

                # Valor em R$ (apenas administradores): cada linha usa o valor da hora do seu mês
                com_valor = False
                if st.session_state["eh_admin"]:
                    linha_rel = funcionarios_df.loc[funcionarios_df['id'] == id_func_rel].iloc[0]
                    if float(linha_rel['salario'] or 0) > 0 or db.listar_todas_vigencias().get(int(id_func_rel)):
                        valores_rs = rg.valores_por_movimento(
                            df_extrato['Data'], df_extrato['Movimentacao'],
                            linha_rel['salario'], linha_rel['carga_horaria'], linha_rel['divisor_horas'], _feriados_set(),
                            db.listar_todas_vigencias().get(int(id_func_rel)))
                        df_extrato_display['Valor (R$)'] = valores_rs
                        df_extrato = df_extrato.copy()
                        df_extrato['Valor (R$)'] = valores_rs
                        com_valor = True
                    else:
                        st.warning("⚠️ Salário não informado para este funcionário. Cadastre em Configurações > Funcionários para ver o valor em R$.")

                # Métrica do saldo
                saldo_atual = db.obter_saldo_atual(id_func_rel)
                cor_saldo = "off" if saldo_atual >= 0 else "inverse"
                if com_valor:
                    col_m1, col_m2 = st.columns(2)
                    col_m1.metric(label="💰 Saldo Atual", value=f"{saldo_atual:.2f} h", delta_color=cor_saldo)
                    col_m2.metric(label="💵 Valor do Período Filtrado", value=_brl(sum(valores_rs)),
                                  help="Soma do Valor (R$) das linhas abaixo; cada linha usa o valor da hora do mês da sua data.")
                else:
                    st.metric(
                        label="💰 Saldo Atual",
                        value=f"{saldo_atual:.2f} h",
                        delta_color=cor_saldo
                    )

                st.dataframe(
                    df_extrato_display,
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "Movimentacao": st.column_config.NumberColumn(format="%.2f h"),
                        "Saldo Acumulado": st.column_config.NumberColumn(format="%.2f h"),
                        "Valor (R$)": st.column_config.NumberColumn(format="R$ %.2f")
                    }
                )

                # Botões de exportação
                col_exp1, col_exp2 = st.columns(2)

                with col_exp1:
                    dados_excel, nome_excel = ut.exportar_extrato_excel(
                        df_extrato,
                        func_relatorio,
                        data_inicio_str,
                        data_fim_str
                    )
                    st.download_button(
                        label="📥 Baixar como Excel",
                        data=dados_excel,
                        file_name=nome_excel,
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        type="primary",
                        use_container_width=True
                    )

                with col_exp2:
                    csv = df_extrato.to_csv(index=False).encode('utf-8')
                    st.download_button(
                        label="📥 Baixar como CSV",
                        data=csv,
                        file_name=f"extrato_{func_relatorio}.csv",
                        mime='text/csv',
                        use_container_width=True
                    )

            else:
                st.info("ℹ️ Nenhum registro encontrado para este período.")

# === MENU: MUDAR SENHA ===
elif menu == "Mudar Senha":
    st.header("🔑 Mudar Senha")

    st.subheader("Alterar minha senha")
    with st.form("form_alterar_senha_propria"):
        senha_atual = st.text_input("Senha Atual", type="password", key="senha_atual_propria")
        senha_nova = st.text_input("Nova Senha", type="password", key="senha_nova_propria")
        senha_nova_conf = st.text_input("Confirmar Nova Senha", type="password", key="senha_nova_conf_propria")
        submit_propria = st.form_submit_button("✔️ Alterar Minha Senha", type="primary", use_container_width=True)

    if submit_propria:
        if not senha_atual or not senha_nova or not senha_nova_conf:
            st.error("❌ Preencha todos os campos.")
        elif len(senha_nova) < 4:
            st.error("❌ A nova senha deve ter pelo menos 4 caracteres.")
        elif senha_nova != senha_nova_conf:
            st.error("❌ A confirmação não corresponde à nova senha.")
        else:
            sucesso, msg = db.alterar_senha(st.session_state["usuario_logado"], senha_atual, senha_nova)
            if sucesso:
                st.success(f"✅ {msg}")
            else:
                st.error(f"❌ {msg}")

    if st.session_state["eh_admin"]:
        st.divider()
        st.subheader("🔐 Redefinir senha de outro usuário (Admin)")
        st.caption("Como administrador, você pode redefinir a senha de qualquer usuário sem precisar da senha atual dele.")

        usuarios_df = db.listar_usuarios()
        lista_usuarios = usuarios_df['username'].tolist()

        with st.form("form_redefinir_senha_admin"):
            usuario_alvo = st.selectbox("Usuário", lista_usuarios, key="usuario_alvo_redefinir")
            nova_senha_admin = st.text_input("Nova Senha", type="password", key="nova_senha_admin")
            nova_senha_admin_conf = st.text_input("Confirmar Nova Senha", type="password", key="nova_senha_admin_conf")
            submit_admin = st.form_submit_button("✔️ Redefinir Senha", type="primary", use_container_width=True)

        if submit_admin:
            if not nova_senha_admin or not nova_senha_admin_conf:
                st.error("❌ Preencha todos os campos.")
            elif len(nova_senha_admin) < 4:
                st.error("❌ A nova senha deve ter pelo menos 4 caracteres.")
            elif nova_senha_admin != nova_senha_admin_conf:
                st.error("❌ A confirmação não corresponde à nova senha.")
            else:
                sucesso, msg = db.redefinir_senha_admin(usuario_alvo, nova_senha_admin)
                if sucesso:
                    st.success(f"✅ {msg}")
                else:
                    st.error(f"❌ {msg}")

# === MENU: CONFIGURAÇÕES ===
elif menu == "Configurações":
    st.header("⚙️ Configurações")

    tab1, tab2, tab3, tab4, tab5 = st.tabs(["👥 Funcionários", "🔐 Usuários", "📆 Feriados", "ℹ️ Sobre", "💾 Backup"])

    # === TAB 1: FUNCIONÁRIOS ===
    with tab1:
        st.subheader("📝 Novo Funcionário")

        novo_func = st.text_input("Nome do Funcionário", key="input_novo_func", placeholder="Ex: João Silva")

        col_nc1, col_nc2 = st.columns(2)
        nova_carga = col_nc1.number_input("Carga horária diária (horas)", min_value=1.0, max_value=12.0, value=8.0, step=0.5, key="input_nova_carga")
        novo_salario = col_nc2.number_input("Salário mensal (R$)", min_value=0.0, value=0.0, step=100.0, format="%.2f", key="input_novo_salario")

        if st.button("✔️ Adicionar Funcionário", type="primary", use_container_width=True):
            if novo_func.strip():
                if db.adicionar_funcionario(novo_func, nova_carga, novo_salario):
                    st.success(f"✅ '{novo_func}' adicionado com sucesso!")
                    st.rerun()
                else:
                    st.warning(f"⚠️ '{novo_func}' já existe no sistema.")
            else:
                st.error("❌ Digite um nome válido.")

        st.divider()
        st.subheader("📋 Funcionários")

        todos_func_df = _listar_funcionarios(incluir_inativos=True)
        funcionarios_df = todos_func_df[todos_func_df["ativo"] == 1].reset_index(drop=True)
        if st.session_state.get("func_status_msg"):
            st.success(st.session_state.pop("func_status_msg"))
        if not todos_func_df.empty:
            tabela_func = todos_func_df.copy()
            tabela_func["Situação"] = tabela_func["ativo"].map({1: "✅ Ativo", 0: "⛔ Desligado"})
            st.dataframe(tabela_func.drop(columns=["ativo"]), hide_index=True, use_container_width=True)

            if st.session_state["eh_admin"]:
                st.divider()
                st.subheader("🚪 Desligar, Reativar ou Excluir Funcionário")
                st.caption("**Desligar** tira o funcionário das telas de lançamento e de ajustes, mas mantém todo o "
                           "histórico de horas nos relatórios (recomendado para demitidos); o login dele fica bloqueado até reativar. **Excluir definitivamente** "
                           "apaga o funcionário, o login dele e TODO o histórico, sem volta — faça um backup antes.")
                rotulos_func = {
                    (r["nome"] if r["ativo"] == 1 else f"{r['nome']} (desligado)"): int(r["id"])
                    for _, r in todos_func_df.iterrows()
                }
                sel_rot = st.selectbox("Funcionário", list(rotulos_func.keys()), key="func_status_sel")
                id_sel = rotulos_func[sel_rot]
                linha_sel = todos_func_df.loc[todos_func_df["id"] == id_sel].iloc[0]
                nome_sel = str(linha_sel["nome"])

                if int(linha_sel["ativo"]) == 1:
                    if st.button(f"⛔ Desligar {nome_sel} (manter histórico)", use_container_width=True, key="btn_desligar"):
                        if db.definir_ativo_funcionario(id_sel, False):
                            st.session_state["func_status_msg"] = f"✅ {nome_sel} foi desligado. O histórico continua nos relatórios."
                            st.rerun()
                        else:
                            st.error("❌ Erro ao desligar o funcionário.")
                else:
                    if st.button(f"♻️ Reativar {nome_sel}", use_container_width=True, key="btn_reativar"):
                        if db.definir_ativo_funcionario(id_sel, True):
                            st.session_state["func_status_msg"] = f"✅ {nome_sel} foi reativado."
                            st.rerun()
                        else:
                            st.error("❌ Erro ao reativar o funcionário.")

                with st.expander("🗑️ Excluir definitivamente (apaga todo o histórico)"):
                    st.warning(f"Isto apaga {nome_sel} e todos os lançamentos, ajustes, fechamentos e mudanças "
                               "de carga/salário dele. Não dá para desfazer.")
                    conf_nome = st.text_input(f"Para confirmar, digite o nome exatamente: {nome_sel}", key=f"func_del_conf_{id_sel}")
                    if st.button("🗑️ Excluir definitivamente", type="primary", disabled=conf_nome.strip() != nome_sel,
                                 use_container_width=True, key="btn_func_del"):
                        ok_del, erro_del = db.deletar_funcionario(id_sel)
                        if ok_del:
                            st.session_state["func_status_msg"] = f"✅ {nome_sel} e todo o histórico foram excluídos."
                            st.rerun()
                        else:
                            st.error(f"❌ Erro ao excluir o funcionário: {erro_del}")

        if not funcionarios_df.empty:

            st.divider()
            st.subheader("⏱️ Carga Horária e Salário")
            st.caption("Ao salvar uma nova carga horária BASE, os saldos dos registros já lançados são recalculados (respeitando mudanças por data, abaixo). Para mudar só a partir de uma data, use a seção \"Mudança a partir de uma data\".")
            f_sel = st.selectbox("Funcionário", funcionarios_df['nome'].tolist(), key="carga_func_sel")
            linha_f = funcionarios_df.loc[funcionarios_df['nome'] == f_sel].iloc[0]
            atual = float(linha_f['carga_horaria'])
            sal_atual = float(linha_f['salario'] or 0)
            div_atual = linha_f['divisor_horas']
            div_atual = 0.0 if div_atual is None or pd.isna(div_atual) else float(div_atual)
            c1, c2, c3 = st.columns(3)
            nova = c1.number_input("Carga diária (horas)", min_value=1.0, max_value=12.0, value=atual, step=0.5, key=f"carga_nova_{f_sel}")
            novo_sal = c2.number_input("Salário mensal (R$)", min_value=0.0, value=sal_atual, step=100.0, format="%.2f", key=f"sal_novo_{f_sel}")
            novo_div = c3.number_input(
                "Divisor fixo em horas/mês (0 = automático)", min_value=0.0, max_value=300.0, value=div_atual, step=1.0,
                help="Automático: valor da hora = salário ÷ (dias úteis do mês × carga diária), descontando os feriados cadastrados. "
                     "Preencha só se quiser um divisor fixo (ex.: 176 = 22 dias × 8h).",
                key=f"div_novo_{f_sel}")
            hoje_cfg = rg.hoje_brasilia()
            feriados_cfg = _feriados_set()
            du_cfg = rg.dias_uteis_mes(hoje_cfg.year, hoje_cfg.month, feriados_cfg)
            vh_prev = rg.valor_hora(novo_sal, nova, novo_div, du_cfg)
            if novo_div > 0:
                base_txt = f"salário ÷ {novo_div:g} h (divisor fixo)"
            else:
                base_txt = f"salário ÷ ({du_cfg} dias úteis × {nova:g}h) neste mês"
            st.info(_brl(vh_prev, "💵 Valor da hora: **", "**") + f" ({base_txt})")
            if st.button("💾 Salvar Carga Horária e Salário", type="primary", use_container_width=True):
                id_f = int(linha_f['id'])
                ok_s = db.atualizar_salario(id_f, novo_sal, novo_div)
                ok_c, qtd = (True, 0)
                if abs(nova - atual) > 1e-9:
                    ok_c, qtd = db.atualizar_carga_horaria(id_f, nova)
                if ok_s and ok_c:
                    msg = f"✅ {f_sel}: {nova:g}h/dia."
                    if qtd:
                        msg += f" {qtd} registro(s) recalculado(s)."
                    st.success(msg)
                    st.rerun()
                else:
                    st.error("❌ Erro ao atualizar os dados do funcionário.")

            st.divider()
            st.subheader("📅 Mudança de Carga Horária / Salário a partir de uma data")
            st.caption("Use quando a carga horária ou o salário muda numa data específica. Os registros ANTERIORES à data "
                       "não são alterados; os da data em diante são recalculados e os relatórios passam a usar os novos valores.")
            id_fv = int(linha_f['id'])
            vigs = db.listar_vigencias(id_fv)
            base_txt_v = f"Base (até a 1ª mudança): {atual:g}h/dia, salário R$ {sal_atual:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
            st.write(base_txt_v)
            if vigs:
                st.dataframe([{"A partir de": v["inicio"][8:10] + "/" + v["inicio"][5:7] + "/" + v["inicio"][:4],
                               "Carga diária (h)": v["carga_horaria"], "Salário (R$)": v["salario"],
                               "Divisor fixo": v["divisor_horas"] or 0} for v in vigs],
                             use_container_width=True, hide_index=True)
            v1, v2, v3, v4 = st.columns(4)
            hoje_v = rg.hoje_brasilia()
            v_ini = v1.date_input("A partir de", value=hoje_v.replace(day=1), format="DD/MM/YYYY", key=f"vig_ini_{f_sel}")
            v_carga = v2.number_input("Nova carga diária (h)", min_value=1.0, max_value=12.0, value=atual, step=0.5, key=f"vig_carga_{f_sel}")
            v_sal = v3.number_input("Novo salário (R$)", min_value=0.0, value=sal_atual, step=100.0, format="%.2f", key=f"vig_sal_{f_sel}")
            v_div = v4.number_input("Divisor fixo (0 = automático)", min_value=0.0, max_value=300.0, value=0.0, step=1.0, key=f"vig_div_{f_sel}")
            if st.button("💾 Salvar mudança a partir da data", type="primary", use_container_width=True, key="btn_salvar_vig"):
                ok_v, qtd_v = db.salvar_vigencia(id_fv, v_ini.strftime('%Y-%m-%d'), v_carga, v_sal, v_div)
                if ok_v:
                    st.session_state["vig_msg"] = f"✅ {f_sel}: {v_carga:g}h/dia e R$ {v_sal:,.2f} a partir de {v_ini.strftime('%d/%m/%Y')}. {qtd_v} registro(s) recalculado(s)."
                    st.rerun()
                else:
                    st.error("❌ Erro ao salvar a mudança.")
            if st.session_state.get("vig_msg"):
                st.success(st.session_state.pop("vig_msg"))
            if vigs:
                with st.expander("🗑️ Remover uma mudança"):
                    opc_v = {v["inicio"][8:10] + "/" + v["inicio"][5:7] + "/" + v["inicio"][:4]: v["inicio"] for v in vigs}
                    sel_v = st.selectbox("Mudança a remover", list(opc_v.keys()), key="vig_del_sel")
                    conf_v = st.checkbox("Confirmo remover esta mudança (os registros dessa data em diante voltam aos valores anteriores)", key="vig_del_conf")
                    if st.button("Remover mudança", disabled=not conf_v, key="btn_vig_del"):
                        ok_d, qtd_d = db.excluir_vigencia(id_fv, opc_v[sel_v])
                        if ok_d:
                            st.session_state["vig_msg"] = f"✅ Mudança removida. {qtd_d} registro(s) recalculado(s)."
                            st.rerun()
                        else:
                            st.error("❌ Erro ao remover.")
        else:
            st.info("ℹ️ Nenhum funcionário cadastrado.")

    # === TAB 2: USUÁRIOS (Apenas Admin) ===
    with tab2:
        if st.session_state["eh_admin"]:
            st.subheader("🔐 Gerenciar Usuários")

            col_novo_user, col_lista_user = st.columns([1, 1])

            with col_novo_user:
                st.markdown("#### Novo Usuário")
                novo_usuario = st.text_input("Username", key="novo_usuario", placeholder="ex: joao.silva")
                nova_senha = st.text_input("Senha", type="password", key="nova_senha")

                funcionarios_df_novo_user = _listar_funcionarios()
                opcoes_vinculo = ["🔧 Nenhum (acesso administrativo)"] + funcionarios_df_novo_user['nome'].tolist()
                vinculo_func = st.selectbox(
                    "Vincular a um Funcionário",
                    opcoes_vinculo,
                    key="vinculo_func_novo_user",
                    help="Se vincular a um funcionário, este usuário só poderá lançar o próprio ponto (sem editar/excluir e sem acesso a Relatórios/Configurações)."
                )

                if vinculo_func == "🔧 Nenhum (acesso administrativo)":
                    novo_admin = st.checkbox("Tornar Admin?", key="novo_admin")
                    id_funcionario_vinculado = None
                else:
                    st.caption("👤 Usuário restrito — sem permissão de administrador.")
                    novo_admin = False
                    id_funcionario_vinculado = int(
                        funcionarios_df_novo_user.loc[funcionarios_df_novo_user['nome'] == vinculo_func, 'id'].values[0]
                    )

                if st.button("✔️ Criar Usuário", type="primary", use_container_width=True):
                    if novo_usuario.strip() and nova_senha.strip():
                        sucesso, msg = db.criar_usuario(novo_usuario, nova_senha, novo_admin, id_funcionario_vinculado)
                        if sucesso:
                            st.success(f"✅ {msg}")
                            st.rerun()
                        else:
                            st.error(f"❌ {msg}")
                    else:
                        st.error("❌ Preencha todos os campos.")

            with col_lista_user:
                st.markdown("#### Usuários Existentes")
                usuarios_df = db.listar_usuarios()
                st.dataframe(
                    usuarios_df,
                    hide_index=True,
                    use_container_width=True,
                    column_config={
                        "eh_admin": st.column_config.CheckboxColumn("Admin?")
                    }
                )

                for txt_v in st.session_state.pop("vinc_msg", []):
                    st.success(txt_v)
                with st.expander("🔗 Vincular usuário a um funcionário"):
                    st.caption("Usuário comum vinculado entra com o próprio nome já selecionado e travado. "
                               "Administrador vinculado continua admin, com o próprio nome já selecionado "
                               "(pode trocar). Escolha 'Nenhum' para desvincular.")
                    alvo_v = st.selectbox("Usuário", usuarios_df['username'].tolist(), key="vinc_user")
                    funcs_v = _listar_funcionarios()
                    opc_v = ["🔧 Nenhum"] + funcs_v['nome'].tolist()
                    atual_v = usuarios_df.loc[usuarios_df['username'] == alvo_v, 'funcionario_vinculado']
                    atual_v = atual_v.values[0] if len(atual_v) else "—"
                    func_v = st.selectbox("Funcionário", opc_v,
                                          index=opc_v.index(atual_v) if atual_v in opc_v else 0,
                                          key=f"vinc_func_{alvo_v}")
                    admin_atual_v = bool(usuarios_df.loc[usuarios_df['username'] == alvo_v, 'eh_admin'].values[0])
                    proprio_v = alvo_v == st.session_state["usuario_logado"]
                    admin_v = st.checkbox("Administrador", value=admin_atual_v or proprio_v,
                                          disabled=proprio_v, key=f"vinc_admin_{alvo_v}",
                                          help="Você não pode tirar o seu próprio acesso de administrador.")
                    if st.button("💾 Salvar vínculo", key="btn_vinc"):
                        id_v = None if func_v == "🔧 Nenhum" else int(
                            funcs_v.loc[funcs_v['nome'] == func_v, 'id'].values[0])
                        ok_v, msg_v = db.alterar_vinculo_usuario(alvo_v, id_v, admin_v or proprio_v)
                        if ok_v:
                            st.session_state["vinc_msg"] = [f"✅ {alvo_v}: {msg_v}"]
                            st.rerun()
                        else:
                            st.error(f"❌ {msg_v}")

                with st.expander("🗑️ Excluir usuário"):
                    st.caption("Apaga só o login. O funcionário e o histórico de horas continuam.")
                    outros_u = [u for u in usuarios_df['username'].tolist() if u != st.session_state["usuario_logado"]]
                    if not outros_u:
                        st.info("Não há outros usuários para excluir.")
                    else:
                        alvo_del = st.selectbox("Usuário", outros_u, key="del_user_sel")
                        conf_del = st.checkbox(f"Confirmo excluir o login {alvo_del}", key=f"del_user_conf_{alvo_del}")
                        if st.button("🗑️ Excluir usuário", key="btn_del_user", disabled=not conf_del):
                            ok_d, msg_d = db.deletar_usuario(alvo_del)
                            if ok_d:
                                st.session_state["vinc_msg"] = [f"✅ {alvo_del}: {msg_d}"]
                                st.rerun()
                            else:
                                st.error(f"❌ {msg_d}")

        else:
            st.warning("⚠️ Apenas administradores podem gerenciar usuários.")

    # === TAB 3: FERIADOS ===
    with tab3:
        st.subheader("📆 Feriados")

        col_add_fer, col_list_fer = st.columns([1, 1])

        with col_add_fer:
            st.markdown("#### Adicionar Feriado")
            data_feriado = st.date_input("Data", key="data_feriado")
            desc_feriado = st.text_input("Descrição", key="desc_feriado", placeholder="Ex: Natal")

            if st.button("✔️ Adicionar", type="primary", use_container_width=True):
                if desc_feriado.strip():
                    if db.adicionar_feriado(data_feriado.strftime('%Y-%m-%d'), desc_feriado):
                        st.success("✅ Feriado adicionado!")
                    else:
                        st.warning("⚠️ Esta data já é um feriado.")
                else:
                    st.error("❌ Informe a descrição do feriado.")

        with col_list_fer:
            st.markdown("#### Feriados Cadastrados")
            feriados_df = db.listar_feriados()
            if not feriados_df.empty:
                st.dataframe(feriados_df, hide_index=True, use_container_width=True)
            else:
                st.info("ℹ️ Nenhum feriado cadastrado.")

    # === TAB 4: SOBRE ===
    with tab4:
        st.markdown("""
        ### 📊 Controle de Ponto e Banco de Horas
        **Versão 2.0 - Otimizada**

        #### 🎯 Funcionalidades:
        - ✅ Lançamento de ponto (entrada/saída)
        - ✅ Cálculo automático de saldo
        - ✅ Suporte a feriados e fins de semana (multiplicadores)
        - ✅ Desconto automático de almoço
        - ✅ Ajustes manuais
        - ✅ Relatórios com filtros interativos
        - ✅ Exportação para Excel formatado
        - ✅ Autenticação multi-usuário

        #### 📋 Regras de Cálculo:
        - **Segunda a Sexta:** 1x (meta: a carga horária de cada funcionário, 8h por padrão)
        - **Sábado:** 1.7x (meta: 0h)
        - **Compensação:** sábado, domingo ou feriado marcado como compensação conta 1x (meta: 0h)
        - **Domingo/Feriado:** 2x (meta: 0h)
        - **Almoço:** Desconto automático de 1h se intervalo > 6h
        - **Valor em R$ (somente admin):** saldo em horas × valor da hora, onde valor da hora = salário ÷ (dias úteis do mês × carga diária), descontando feriados cadastrados; cada lançamento usa o mês da sua data. Opcionalmente, divisor fixo por funcionário

        #### 💡 Dicas:
        - Guarde as senhas dos usuários em local seguro
        - Exporte regularmente seus dados
        - Verifique os feriados cadastrados periodicamente

        ---
        *Desenvolvido com Python, Streamlit, SQLite e ❤️*
        """)

    # === TAB 5: BACKUP COMPLETO (Apenas Admin) ===
    with tab5:
        st.subheader("💾 Backup Completo do Banco de Dados")
        st.caption(
            "Gera um arquivo Excel com uma cópia bruta e completa de todas as "
            "tabelas do banco na nuvem (Turso): funcionários, registros de "
            "ponto, ajustes, feriados e usuários. Use isso periodicamente para "
            "guardar uma cópia de segurança fora do Turso (ex.: no seu OneDrive)."
        )
        st.warning(
            "⚠️ O arquivo gerado inclui a aba **usuarios**, com os hashes de "
            "senha (bcrypt) de cada login. Não são as senhas em texto puro, "
            "mas ainda assim guarde este arquivo em local seguro e não o "
            "compartilhe livremente."
        )

        if st.button("📦 Gerar Backup Completo", type="primary", use_container_width=True):
            with st.spinner("Consultando todas as tabelas no banco..."):
                tabelas = db.obter_backup_completo()
                arquivo_backup, nome_arquivo_backup = ut.exportar_backup_completo_excel(tabelas)

            resumo_linhas = ", ".join(f"{nome}: {len(df)}" for nome, df in tabelas.items())
            st.success(f"✅ Backup gerado! ({resumo_linhas})")

            st.download_button(
                label="⬇️ Baixar Backup Completo (.xlsx)",
                data=arquivo_backup,
                file_name=nome_arquivo_backup,
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                type="primary",
                use_container_width=True,
            )
