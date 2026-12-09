# Envio das respostas pendentes por SMTP (job send_message) e liberação de trabalhos travados.
# Regras em docs/data-model/flows.md ("Enviar") e docs/data-model/tables-support.md ("Tentativas").
import imaplib
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime

import psycopg

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
# Espera após a 1ª, 2ª, 3ª e 4ª falha (em minutos). Na 5ª o trabalho vira failed.
RETRY_MINUTES = [1, 5, 15, 60]
STUCK_MINUTES = 15
SENT_FOLDER_ATTR = '\\Sent'
STUCK_ERROR = f'trabalho travado há mais de {STUCK_MINUTES} minutos'


@dataclass
class Reply:
    body: str
    message_id_header: str
    recipients: list[str]
    subject: str
    in_reply_to: str | None
    references: list[str]


def _take_job(conn: psycopg.Connection) -> tuple | None:
    """Pega um send_message vencido, marca running e confirma: o envio é rede e não segura trava."""
    with conn.transaction():
        row = conn.execute(
            """SELECT id, message_id, attempts FROM job
               WHERE status = 'pending' AND run_after <= now() AND kind = 'send_message'
               ORDER BY run_after
               FOR UPDATE SKIP LOCKED LIMIT 1"""
        ).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE job SET status = 'running', locked_at = now() WHERE id = %s", (row[0],))
    return row


def _load_reply(conn: psycopg.Connection, message_id) -> Reply:
    """Dados do e-mail a enviar: o corpo, os cabeçalhos da conversa e o assunto do ticket."""
    row = conn.execute(
        """SELECT m.body, m.message_id_header, m.recipients, m.recorded_at, t.subject, t.id
           FROM message m JOIN ticket t ON t.id = m.ticket_id WHERE m.id = %s""",
        (message_id,),
    ).fetchone()
    body, message_id_header, recipients, recorded_at, subject, ticket_id = row

    # In-Reply-To: a última mensagem do cliente gravada antes da resposta.
    row = conn.execute(
        """SELECT message_id_header FROM message
           WHERE ticket_id = %s AND customer_id IS NOT NULL AND (recorded_at, id) < (%s, %s)
           ORDER BY recorded_at DESC, id DESC LIMIT 1""",
        (ticket_id, recorded_at, message_id),
    ).fetchone()
    in_reply_to = row[0] if row is not None else None

    # References: a cadeia do ticket antes da resposta; respostas da equipe que não saíram ficam fora.
    references = [
        header for (header,) in conn.execute(
            """SELECT message_id_header FROM message
               WHERE ticket_id = %s AND (recorded_at, id) < (%s, %s)
                 AND (customer_id IS NOT NULL OR delivery_status = 'sent')
               ORDER BY recorded_at, id""",
            (ticket_id, recorded_at, message_id),
        ).fetchall()
    ]

    return Reply(body, message_id_header, list(recipients), subject or '', in_reply_to, references)


def _reply_subject(subject: str) -> str:
    """"Re: " + assunto; quem já começa com re: (qualquer caixa) fica igual; vazio vira "Re:"."""
    subject = subject.strip()
    if not subject:
        return 'Re:'
    if subject.lower().startswith('re:'):
        return subject
    return f'Re: {subject}'


def _build(reply: Reply, from_address: str) -> EmailMessage:
    msg = EmailMessage()
    msg['From'] = from_address
    msg['To'] = ', '.join(reply.recipients)
    msg['Message-ID'] = reply.message_id_header
    msg['Subject'] = _reply_subject(reply.subject)
    msg['Date'] = format_datetime(datetime.now(UTC))
    if reply.in_reply_to:
        msg['In-Reply-To'] = reply.in_reply_to
    if reply.references:
        msg['References'] = ' '.join(reply.references)
    msg.set_content(reply.body)
    return msg


def _find_sent_folder(imap) -> str:
    """A pasta de enviados pelo atributo \\Sent do LIST: o Gmail traduz o nome para o idioma da conta."""
    status, data = imap.list()
    if status != 'OK':
        raise imaplib.IMAP4.error(f'LIST falhou: {status} {data!r}')
    for line in data or []:
        match = re.fullmatch(rb'\((?P<flags>[^)]*)\) "(?P<delim>[^"]*)" "?([^"]*)"?', line.strip())
        if match is None or SENT_FOLDER_ATTR.encode() not in match.group('flags').split():
            continue
        return match.group(3).decode('utf-8', errors='replace')
    raise imaplib.IMAP4.error('pasta de enviados (\\Sent) não encontrada no LIST')


def _in_sent(imap, message_id: str) -> bool:
    """O Message-ID está na pasta de enviados? A pasta vai entre aspas (o nome tem espaço), só leitura."""
    folder = _find_sent_folder(imap)
    status, data = imap.select(f'"{folder}"', readonly=True)
    if status != 'OK':
        raise imaplib.IMAP4.error(f'SELECT de enviados falhou: {status} {data!r}')
    status, data = imap.uid('SEARCH', 'HEADER', 'Message-ID', message_id)
    if status != 'OK':
        raise imaplib.IMAP4.error(f'SEARCH em enviados falhou: {status} {data!r}')
    return bool(data and data[0])


def _mark_sent(conn: psycopg.Connection, job_id, message_id) -> None:
    with conn.transaction():
        conn.execute("UPDATE message SET delivery_status = 'sent', sent_at = now() WHERE id = %s", (message_id,))
        conn.execute(
            "UPDATE job SET status = 'done', locked_at = NULL, last_error = NULL WHERE id = %s", (job_id,),
        )


def _record_failure(conn: psycopg.Connection, job_id, message_id, attempts: int, error_text: str) -> None:
    """Uma falha: attempts + 1 e espera, ou failed na 5ª — o trabalho e a mensagem."""
    if attempts + 1 >= MAX_ATTEMPTS:
        with conn.transaction():
            conn.execute(
                """UPDATE job SET status = 'failed', attempts = attempts + 1, locked_at = NULL, last_error = %s
                   WHERE id = %s""",
                (error_text, job_id),
            )
            conn.execute("UPDATE message SET delivery_status = 'failed' WHERE id = %s", (message_id,))
        return
    conn.execute(
        """UPDATE job SET status = 'pending', attempts = attempts + 1, locked_at = NULL,
                  last_error = %s, run_after = now() + make_interval(mins => %s)
           WHERE id = %s""",
        (error_text, RETRY_MINUTES[attempts], job_id),
    )


def send_next(conn: psycopg.Connection, smtp, imap, from_address: str) -> bool:
    """Um trabalho de envio. `smtp` e `imap` são as conexões já prontas (Gmail ou falsas dos testes).

    Devolve False quando não havia trabalho. Erro (SMTP, IMAP ou montagem) não levanta: o job
    ganha attempts + 1, last_error e run_after pela espera das tentativas; na 5ª falha, vira failed.
    """
    job = _take_job(conn)
    if job is None:
        return False
    job_id, message_id, attempts = job

    try:
        reply = _load_reply(conn, message_id)
        # Nova tentativa: o processo pode ter caído depois de enviar. Procura em enviados antes.
        if attempts > 0 and _in_sent(imap, reply.message_id_header):
            _mark_sent(conn, job_id, message_id)
            return True
        smtp.send_message(_build(reply, from_address), from_addr=from_address)
    except Exception as error:
        logger.error('falha ao enviar a mensagem %s', message_id, exc_info=True)
        # str(error) pode vir vazio: o nome do tipo garante um last_error legível.
        _record_failure(conn, job_id, message_id, attempts, f'{type(error).__name__}: {error}')
        return True

    _mark_sent(conn, job_id, message_id)
    return True


def release_stuck(conn: psycopg.Connection) -> int:
    """Trabalhos send_message travados (running há mais de 15 min) voltam para pending,
    contando como uma falha; na 5ª tentativa viram failed. Devolve quantos liberou."""
    # Tudo numa transação: a trava do SELECT só sai no commit, e outro processo pula a linha (SKIP LOCKED).
    released = 0
    with conn.transaction():
        stuck = conn.execute(
            """SELECT id, message_id, attempts FROM job
               WHERE kind = 'send_message' AND status = 'running'
                 AND locked_at < now() - make_interval(mins => %s)
               FOR UPDATE SKIP LOCKED""",
            (STUCK_MINUTES,),
        ).fetchall()
        for job_id, message_id, attempts in stuck:
            _record_failure(conn, job_id, message_id, attempts, STUCK_ERROR)
            released += 1
    return released
