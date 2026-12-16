from datetime import datetime, timedelta, timezone

# Fuso horário de Brasília. O servidor (Streamlit Cloud) roda em UTC, então
# 'date.today()' / 'datetime.now()' sem fuso NÃO refletem o horário de Brasília.
# Se o banco de fusos do sistema não estiver disponível, usa UTC-3 fixo
# (o Brasil não tem horário de verão desde 2019).
try:
    from zoneinfo import ZoneInfo
    FUSO_BRASILIA = ZoneInfo("America/Sao_Paulo")
except Exception:
    FUSO_BRASILIA = timezone(timedelta(hours=-3))


def agora_brasilia():
    """Data e hora atuais em Brasília."""
    return datetime.now(FUSO_BRASILIA)


def hoje_brasilia():
    """Data de hoje em Brasília (use no lugar de date.today())."""
    return agora_brasilia().date()


def validar_horario_nao_futuro(data_str, *horarios):
    """
    Impede lançamentos com data ou horário no futuro, pelo relógio de Brasília.
    - data_str: 'AAAA-MM-DD'
    - horarios: um ou mais 'HH:MM' (vazios são ignorados)
    Retorna (ok, mensagem). Se ok=False, a mensagem explica o motivo.
    """
    agora = agora_brasilia()
    hoje = agora.date()
    data_obj = datetime.strptime(data_str, '%Y-%m-%d').date()

    if data_obj > hoje:
        return False, (
            f"Não é permitido lançar em data futura. "
            f"Hoje em Brasília é {hoje.strftime('%d/%m/%Y')}."
        )

    if data_obj == hoje:
        hora_atual = agora.strftime('%H:%M')
        for h in horarios:
            if h and h > hora_atual:
                return False, (
                    f"Não é permitido lançar horário futuro. "
                    f"Agora em Brasília são {hora_atual} e você informou {h}."
                )

    return True, ""


def validar_entrada_horario_atual(data_str, hora_str, tolerancia_min=10):
    """
    Regra da ENTRADA para usuários comuns: só vale o dia de hoje e um horário
    entre (agora - tolerancia_min) e agora, pelo relógio de Brasília.
    Não aceita horário anterior a essa janela nem horário futuro.
    Retorna (ok, mensagem).
    """
    agora = agora_brasilia()
    hoje = agora.date()
    data_obj = datetime.strptime(data_str, '%Y-%m-%d').date()

    if data_obj != hoje:
        return False, (
            f"A entrada só pode ser registrada no dia de hoje "
            f"({hoje.strftime('%d/%m/%Y')}). Retroativos são feitos pelo administrador."
        )

    hh, mm = map(int, hora_str.split(':'))
    minutos_informado = hh * 60 + mm
    minutos_agora = agora.hour * 60 + agora.minute
    hora_atual = agora.strftime('%H:%M')

    if minutos_informado > minutos_agora:
        return False, (
            f"Não é permitido lançar horário futuro. "
            f"Agora em Brasília são {hora_atual} e você informou {hora_str}."
        )

    if minutos_informado < minutos_agora - tolerancia_min:
        return False, (
            f"Horário anterior ao permitido. Agora em Brasília são {hora_atual}; "
            f"a entrada aceita de {tolerancia_min} min atrás até agora. "
            f"Retroativos são feitos pelo administrador."
        )

    return True, ""


def dia_bloqueado_para_usuario(data_str, is_feriado=False):
    """
    Sábados, domingos e feriados só podem ser lançados por administradores.
    Retorna (bloqueado, motivo).
    """
    data_obj = datetime.strptime(data_str, '%Y-%m-%d').date()
    dia = data_obj.weekday()
    if dia == 5:
        return True, "Sábado."
    if dia == 6:
        return True, "Domingo."
    if is_feriado:
        return True, "Feriado."
    return False, ""


def dia_sem_expediente(data_str, is_feriado=False):
    """Sábado, domingo ou feriado (dias em que a meta é 0h e há multiplicador)."""
    return is_feriado or datetime.strptime(data_str, '%Y-%m-%d').weekday() >= 5


def calcular_saldo(entrada_str, saida_str, data_str, is_feriado=False, ignorar_almoco=False, carga_horaria=8.0,
                   compensacao=False):
    """
    Calcula o saldo de horas decimais do dia baseado nas regras de negócio estabelecidas.
    carga_horaria: meta diária do funcionário em horas (8h padrão; 6h etc.).
    compensacao: em sábado, domingo ou feriado trabalhado como compensação, as
    horas contam 1x (sem 1,7 / 2x), com meta 0h. Em dia útil não muda nada.
    O desconto automático de 1h de almoço vale para todos: se a permanência
    passar de 6h, desconta 1h de intervalo, qualquer que seja a carga horária.
    """
    fmt_hora = '%H:%M'
    t_entrada = datetime.strptime(entrada_str, fmt_hora)
    t_saida = datetime.strptime(saida_str, fmt_hora)
    
    diff_minutos = (t_saida - t_entrada).total_seconds() / 60.0
    
    # Regra do Almoço: Desconta 1h se intervalo > 6h (360 min) e não houve exceção
    descontou_almoco = False
    if not ignorar_almoco and diff_minutos > 360:
        diff_minutos -= 60
        descontou_almoco = True
        
    horas_trabalhadas = diff_minutos / 60.0
    
    # Identificar dia da semana (0=Segunda ... 5=Sábado, 6=Domingo)
    data_obj = datetime.strptime(data_str, '%Y-%m-%d')
    dia_semana = data_obj.weekday()
    
    # Multiplicadores e Meta Diária
    if compensacao and (dia_semana >= 5 or is_feriado):
        horas_computadas = horas_trabalhadas  # compensação: sem multiplicador
        meta = 0.0
    elif dia_semana == 6 or is_feriado:
        horas_computadas = horas_trabalhadas * 2.0  # +100%
        meta = 0.0
    elif dia_semana == 5:
        horas_computadas = horas_trabalhadas * 1.7  # +70%
        meta = 0.0
    else:
        horas_computadas = horas_trabalhadas
        meta = float(carga_horaria) if not is_feriado else 0.0
        
    saldo_dia = horas_computadas - meta
    
    return round(saldo_dia, 2), descontou_almoco


def dias_uteis_mes(ano, mes, feriados=None):
    """Dias úteis do mês: segunda a sexta, descontando os feriados informados
    (conjunto de strings 'AAAA-MM-DD')."""
    import calendar
    feriados = feriados or set()
    total = 0
    for dia in range(1, calendar.monthrange(ano, mes)[1] + 1):
        d = datetime(ano, mes, dia)
        if d.weekday() < 5 and d.strftime('%Y-%m-%d') not in feriados:
            total += 1
    return total


def valor_hora(salario, carga_horaria, divisor=None, dias_uteis=None):
    """
    Valor da hora normal em R$ (contrato de prestador/MEI, sem descanso remunerado):
      - divisor fixo informado (> 0):  salário / divisor
      - senão:  salário / (dias úteis do mês x carga horária diária)
    """
    try:
        salario = float(salario or 0)
    except (TypeError, ValueError):
        return 0.0
    if salario <= 0:
        return 0.0
    try:
        div = float(divisor) if divisor is not None else 0.0
    except (TypeError, ValueError):
        div = 0.0
    if not div or div != div or div <= 0:  # None, 0, NaN ou negativo -> automático
        if not dias_uteis:
            return 0.0
        div = float(dias_uteis) * float(carga_horaria)
    return round(salario / div, 4)


def parametros_na_data(data, base, vigencias=None):
    """
    Parâmetros (carga_horaria, salario, divisor) vigentes numa data.
    base: tupla (carga, salario, divisor) cadastrada no funcionário (vale antes da 1ª vigência).
    vigencias: lista de (inicio 'AAAA-MM-DD', carga, salario, divisor); vale a última com inicio <= data.
    """
    d = str(data)[:10]
    atual = tuple(base)
    for inicio, carga, salario, divisor in sorted(vigencias or [], key=lambda v: str(v[0])[:10]):
        if str(inicio)[:10] <= d:
            atual = (carga, salario, divisor)
    return atual


def valores_por_movimento(datas, movimentos, salario, carga_horaria, divisor=None, feriados=None, vigencias=None):
    """
    Converte cada movimentação (horas) em R$, usando o valor da hora do MÊS
    da própria data (e, se houver vigências, a carga/salário vigentes na data).
    Retorna lista de floats (mesma ordem de entrada).
    """
    feriados = feriados or set()
    cache = {}
    saida = []
    for data, mov in zip(datas, movimentos):
        carga, sal, div = parametros_na_data(data, (carga_horaria, salario, divisor), vigencias)
        chave = (str(data)[:7], carga, sal, div)
        if chave not in cache:
            ano, mes = int(chave[0][:4]), int(chave[0][5:7])
            cache[chave] = valor_hora(sal, carga, div, dias_uteis_mes(ano, mes, feriados))
        saida.append(round(float(mov) * cache[chave], 2))
    return saida


def dias_sem_registro(ano, mes, registros, feriados=None, inicio=None, ate=None):
    """
    Dias úteis (segunda a sexta, fora feriados cadastrados) do mês em que o
    funcionário não tem registro completo, para o alerta do fechamento.
    - registros: {'AAAA-MM-DD': (entrada, saida, falta_injustificada)}
    - feriados: conjunto de datas 'AAAA-MM-DD' a ignorar
    - inicio: primeira data a conferir (ex.: primeiro lançamento do funcionário)
    - ate: última data a conferir (ex.: ontem; dias futuros não contam)
    Retorna lista de (data 'AAAA-MM-DD', 'Sem registro' | 'Só entrada (sem saída)').
    Falta injustificada lançada conta como registrada.
    """
    from datetime import date as _date
    feriados = feriados or set()
    dia = _date(ano, mes, 1)
    pendentes = []
    while dia.month == mes:
        if (inicio is None or dia >= inicio) and (ate is None or dia <= ate) \
                and dia.weekday() < 5:
            chave = dia.strftime('%Y-%m-%d')
            if chave not in feriados:
                reg = registros.get(chave)
                if reg is None:
                    pendentes.append((chave, "Sem registro"))
                else:
                    entrada, saida, falta = reg
                    if not falta and (not entrada or not saida):
                        pendentes.append((chave, "Só entrada (sem saída)"))
        dia += timedelta(days=1)
    return pendentes
