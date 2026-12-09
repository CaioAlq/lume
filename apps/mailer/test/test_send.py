# Especifica o envio das respostas (docs/data-model/flows.md, "Enviar").
import importlib
import logging
import smtplib
from email.utils import getaddresses

import pytest

from conftest import _connect
from fake_imap import FakeImap
from fake_smtp import FakeSmtp
from helpers import OWN, make_email, rows
from mailer.ingest import ingest

FROM = 'suporte@lume.test'
REPLY_ID = '<r1@lume.test>'
SENT = '[Gmail]/E-mails enviados'


@pytest.fixture
def send():
    """O módulo testado. Importado aqui, e não no topo, para que enquanto ele não existir cada
    teste falhe sozinho e os outros testes do mailer continuem rodando."""
    return importlib.import_module('mailer.send')


@pytest.fixture
def imap():
    return FakeImap()


@pytest.fixture
def smtp():
    return FakeSmtp()


@pytest.fixture
def other_conn(database):
    """Uma segunda conexão, como a de outro processo do mailer."""
    with _connect(database) as connection:
        yield connection


def ai_staff(conn):
    return conn.execute("SELECT id FROM staff WHERE kind = 'ai'").fetchone()[0]


def staff_message(conn, ticket_id, header, *, delivery='pending', recipients=('ana@cliente.test',),
                  body='Oi Ana, já liberamos o seu acesso.'):
    """Uma resposta da equipe, como a api grava (pending) ou como ela fica depois do envio."""
    sent_at = 'now()' if delivery == 'sent' else 'NULL'
    return conn.execute(
        f"""INSERT INTO message (ticket_id, staff_id, body, message_id_header, recorded_at, delivery_status, sent_at, recipients)
            VALUES (%s, %s, %s, %s, now(), %s, {sent_at}, %s) RETURNING id""",
        (ticket_id, ai_staff(conn), body, header, delivery, list(recipients)),
    ).fetchone()[0]


def send_job(conn, message_id, attempts=0):
    return conn.execute(
        "INSERT INTO job (kind, message_id, attempts) VALUES ('send_message', %s, %s) RETURNING id",
        (message_id, attempts),
    ).fetchone()[0]


def reply_ready(conn, *, subject='Não consigo entrar', attempts=0, **message):
    """Um ticket com o e-mail do cliente e uma resposta da equipe esperando envio. Devolve (message_id, job_id)."""
    ticket_id = ingest(conn, make_email(subject=subject, message_id='<a1@cliente.test>'), OWN)
    message_id = staff_message(conn, ticket_id, REPLY_ID, **message)
    return message_id, send_job(conn, message_id, attempts)


def job_state(conn, job_id):
    [row] = rows(
        conn,
        """SELECT status, attempts, locked_at IS NOT NULL, last_error,
                  extract(epoch FROM run_after - now())::int
           FROM job WHERE id = %s""",
        job_id,
    )
    return dict(zip(('status', 'attempts', 'locked', 'last_error', 'due_in'), row))


def delivery(conn, message_id):
    [row] = rows(conn, 'SELECT delivery_status, sent_at IS NOT NULL FROM message WHERE id = %s', message_id)
    return row


def make_stuck(conn, job_id, minutes):
    conn.execute(
        "UPDATE job SET status = 'running', locked_at = now() - make_interval(mins => %s) WHERE id = %s",
        (minutes, job_id),
    )


# --- pegar o trabalho --------------------------------------------------------------------


def test_empty_queue_returns_false(send, conn, imap, smtp):
    """Sem trabalho para fazer, send_next devolve False e não envia nada."""
    assert send.send_next(conn, smtp, imap, FROM) is False
    assert smtp.sent == []


def test_ignores_process_inbound_jobs(send, conn, imap, smtp):
    """O mailer só pega send_message; o process_inbound é do worker e continua pending."""
    ingest(conn, make_email(), OWN)

    assert send.send_next(conn, smtp, imap, FROM) is False
    assert rows(conn, 'SELECT kind, status FROM job') == [('process_inbound', 'pending')]


def test_ignores_job_scheduled_for_later(send, conn, imap, smtp):
    """Trabalho com run_after no futuro espera a hora dele."""
    _, job_id = reply_ready(conn)
    conn.execute("UPDATE job SET run_after = now() + interval '10 minutes' WHERE id = %s", (job_id,))

    assert send.send_next(conn, smtp, imap, FROM) is False
    assert smtp.sent == []


def test_takes_the_oldest_run_after_first(send, conn, imap, smtp):
    """Entre os trabalhos vencidos, pega primeiro o de run_after mais antigo."""
    first = ingest(conn, make_email(message_id='<a1@cliente.test>'), OWN)
    second = ingest(conn, make_email(message_id='<b1@cliente.test>', from_='bia@cliente.test'), OWN)
    send_job(conn, staff_message(conn, first, '<r1@lume.test>'))
    later = send_job(conn, staff_message(conn, second, '<r2@lume.test>'))
    conn.execute("UPDATE job SET run_after = now() - interval '1 hour' WHERE id = %s", (later,))

    send.send_next(conn, smtp, imap, FROM)

    assert [m['Message-ID'] for m in smtp.sent] == ['<r2@lume.test>']


def test_skips_job_locked_by_another_process(send, conn, other_conn, imap, smtp):
    """Trabalho travado (FOR UPDATE) por outro processo é pulado, sem esperar (SKIP LOCKED)."""
    _, job_id = reply_ready(conn)
    conn.execute("SET lock_timeout = '2s'")  # sem SKIP LOCKED, o teste falha em 2 s em vez de travar
    with other_conn.transaction():
        other_conn.execute('SELECT 1 FROM job WHERE id = %s FOR UPDATE', (job_id,))

        assert send.send_next(conn, smtp, imap, FROM) is False
        assert smtp.sent == []


def test_job_is_running_and_committed_while_sending(send, conn, other_conn, imap, smtp):
    """Durante o envio, o trabalho já está running com locked_at, visível para os outros processos."""
    _, job_id = reply_ready(conn)
    seen = []
    smtp.on_send = lambda msg: seen.append(job_state(other_conn, job_id))

    send.send_next(conn, smtp, imap, FROM)

    assert [(s['status'], s['locked']) for s in seen] == [('running', True)]


def test_sends_once_per_job(send, conn, imap, smtp):
    """Depois de enviado, o trabalho não é pego de novo."""
    reply_ready(conn)

    assert send.send_next(conn, smtp, imap, FROM) is True
    assert send.send_next(conn, smtp, imap, FROM) is False
    assert len(smtp.sent) == 1


# --- o e-mail enviado --------------------------------------------------------------------


def test_success_marks_message_sent_and_job_done(send, conn, imap, smtp):
    """Enviado: a mensagem vira sent com sent_at, e o trabalho vira done sem locked_at."""
    message_id, job_id = reply_ready(conn)

    assert send.send_next(conn, smtp, imap, FROM) is True

    assert len(smtp.sent) == 1
    assert delivery(conn, message_id) == ('sent', True)
    state = job_state(conn, job_id)
    assert (state['status'], state['attempts'], state['locked'], state['last_error']) == ('done', 0, False, None)


def test_headers_from_to_and_message_id(send, conn, imap, smtp):
    """From é a caixa de suporte, To tem todos os recipients e o Message-ID é o que a api gravou."""
    reply_ready(conn, recipients=('ana@cliente.test', 'bruno@cliente.test'))

    send.send_next(conn, smtp, imap, FROM)

    [msg] = smtp.sent
    assert getaddresses([msg['From']]) == [('', FROM)]
    assert [address for _, address in getaddresses([msg['To']])] == ['ana@cliente.test', 'bruno@cliente.test']
    assert msg['Message-ID'] == REPLY_ID
    assert msg['Date'] is not None


@pytest.mark.parametrize(
    ('subject', 'expected'),
    [
        ('Não consigo entrar', 'Re: Não consigo entrar'),
        ('RE: Fatura em dobro', 'RE: Fatura em dobro'),
        ('re:fatura', 're:fatura'),
        (None, 'Re:'),
    ],
)
def test_subject_is_re_plus_ticket_subject(send, conn, imap, smtp, subject, expected):
    """Assunto = "Re: " + assunto do ticket; não repete se já começa com re: (qualquer caixa); vazio vira "Re:"."""
    reply_ready(conn, subject=subject)

    send.send_next(conn, smtp, imap, FROM)

    assert smtp.sent[0]['Subject'] == expected


def test_body_is_the_message_text(send, conn, imap, smtp):
    """O corpo é o texto da mensagem, em text/plain."""
    reply_ready(conn, body='Oi Ana,\n\nJá liberamos o seu acesso. Ação concluída.')

    send.send_next(conn, smtp, imap, FROM)

    body = smtp.sent[0].get_body(('plain',))
    assert body.get_content().strip() == 'Oi Ana,\n\nJá liberamos o seu acesso. Ação concluída.'


def conversation(conn):
    """Cliente (a1) → equipe (r0) → cliente (a2) → equipe (r2) → resposta que falhou (rf) → a nossa (r1) → cliente (a3)."""
    ticket_id = ingest(conn, make_email(message_id='<a1@cliente.test>'), OWN)
    staff_message(conn, ticket_id, '<r0@lume.test>', delivery='sent')
    ingest(conn, make_email(message_id='<a2@cliente.test>', in_reply_to='<r0@lume.test>'), OWN)
    staff_message(conn, ticket_id, '<r2@lume.test>', delivery='sent')
    staff_message(conn, ticket_id, '<rf@lume.test>', delivery='failed')
    send_job(conn, staff_message(conn, ticket_id, REPLY_ID))
    ingest(conn, make_email(message_id='<a3@cliente.test>', in_reply_to='<r0@lume.test>'), OWN)


def test_in_reply_to_is_the_last_customer_message_before_the_reply(send, conn, imap, smtp):
    """In-Reply-To é a última mensagem do CLIENTE gravada antes da resposta (a que chegou depois não conta)."""
    conversation(conn)

    send.send_next(conn, smtp, imap, FROM)

    assert smtp.sent[0]['In-Reply-To'] == '<a2@cliente.test>'


def test_references_is_the_ticket_chain_before_the_reply(send, conn, imap, smtp):
    """References é a cadeia do ticket antes da resposta, em ordem; resposta que não saiu fica de fora."""
    conversation(conn)

    send.send_next(conn, smtp, imap, FROM)

    assert smtp.sent[0]['References'].split() == ['<a1@cliente.test>', '<r0@lume.test>', '<a2@cliente.test>', '<r2@lume.test>']


# --- falha e nova tentativa --------------------------------------------------------------


@pytest.mark.parametrize(('attempts', 'minutes'), [(0, 1), (1, 5), (2, 15), (3, 60)])
def test_smtp_error_schedules_a_retry(send, conn, imap, smtp, caplog, attempts, minutes):
    """Erro no envio: attempts + 1, pending de novo e run_after daqui a 1, 5, 15 ou 60 min; loga e não levanta."""
    message_id, job_id = reply_ready(conn, attempts=attempts)
    smtp.error = smtplib.SMTPServerDisconnected('conexão caiu')

    with caplog.at_level(logging.ERROR):
        assert send.send_next(conn, smtp, imap, FROM) is True

    state = job_state(conn, job_id)
    assert (state['status'], state['attempts'], state['locked']) == ('pending', attempts + 1, False)
    assert 'conexão caiu' in state['last_error']
    assert abs(state['due_in'] - minutes * 60) <= 5
    assert delivery(conn, message_id) == ('pending', False)
    assert any(r.levelno >= logging.ERROR and r.exc_info for r in caplog.records)


def test_fifth_failure_marks_job_and_message_failed(send, conn, imap, smtp):
    """Na 5ª falha o trabalho vira failed, e a mensagem também (sem sent_at)."""
    message_id, job_id = reply_ready(conn, attempts=4)
    smtp.error = smtplib.SMTPServerDisconnected('conexão caiu')

    send.send_next(conn, smtp, imap, FROM)

    state = job_state(conn, job_id)
    assert (state['status'], state['attempts'], state['locked']) == ('failed', 5, False)
    assert 'conexão caiu' in state['last_error']
    assert delivery(conn, message_id) == ('failed', False)


def test_error_looking_in_sent_is_a_failure_and_sends_nothing(send, conn, imap, smtp):
    """Erro ao consultar enviados conta como falha, e nada é enviado."""
    _, job_id = reply_ready(conn, attempts=1)
    imap.list_status = 'NO'

    send.send_next(conn, smtp, imap, FROM)

    assert smtp.sent == []
    state = job_state(conn, job_id)
    assert (state['status'], state['attempts']) == ('pending', 2)


# --- não enviar duas vezes ---------------------------------------------------------------


def test_first_attempt_does_not_look_in_sent(send, conn, imap, smtp):
    """Na primeira tentativa (attempts = 0) envia direto, sem nenhum comando IMAP."""
    reply_ready(conn)

    send.send_next(conn, smtp, imap, FROM)

    assert imap.commands == []
    assert len(smtp.sent) == 1


def test_retry_already_in_sent_is_marked_sent_without_sending(send, conn, imap, smtp):
    """Numa nova tentativa, se o Message-ID já está em enviados, só marca sent: não envia de novo."""
    message_id, job_id = reply_ready(conn, attempts=1)
    imap.sent_ids.add(REPLY_ID)

    assert send.send_next(conn, smtp, imap, FROM) is True

    assert smtp.sent == []
    assert delivery(conn, message_id) == ('sent', True)
    assert job_state(conn, job_id)['status'] == 'done'


def test_retry_not_in_sent_searches_the_sent_folder_then_sends(send, conn, imap, smtp):
    """A pasta de enviados é achada pelo atributo \\Sent do LIST (o nome é traduzido) e aberta só para leitura."""
    message_id, _ = reply_ready(conn, attempts=1)

    send.send_next(conn, smtp, imap, FROM)

    assert ('SELECT', SENT, True) in imap.commands
    assert ('SEARCH HEADER', SENT, REPLY_ID) in imap.commands
    assert len(smtp.sent) == 1
    assert delivery(conn, message_id) == ('sent', True)


# --- trabalho travado --------------------------------------------------------------------


def test_stuck_job_goes_back_to_pending_counting_an_attempt(send, conn):
    """running há mais de 15 min volta para pending, conta tentativa e espera como uma falha (1 min)."""
    _, job_id = reply_ready(conn)
    make_stuck(conn, job_id, minutes=16)

    assert send.release_stuck(conn) == 1

    state = job_state(conn, job_id)
    assert (state['status'], state['attempts'], state['locked']) == ('pending', 1, False)
    assert state['last_error']
    assert abs(state['due_in'] - 60) <= 5


def test_job_running_for_less_than_15_minutes_is_left_alone(send, conn):
    """running há menos de 15 min continua como está."""
    _, job_id = reply_ready(conn)
    make_stuck(conn, job_id, minutes=14)

    assert send.release_stuck(conn) == 0
    assert job_state(conn, job_id)['status'] == 'running'


def test_stuck_job_on_its_fifth_attempt_fails(send, conn):
    """Travado na 5ª tentativa: o trabalho vira failed, e a mensagem também."""
    message_id, job_id = reply_ready(conn, attempts=4)
    make_stuck(conn, job_id, minutes=16)

    send.release_stuck(conn)

    state = job_state(conn, job_id)
    assert (state['status'], state['attempts'], state['locked']) == ('failed', 5, False)
    assert state['last_error']
    assert delivery(conn, message_id) == ('failed', False)


def test_stuck_process_inbound_is_left_for_the_worker(send, conn):
    """process_inbound travado não é do mailer: fica como está."""
    ingest(conn, make_email(), OWN)
    [(job_id,)] = rows(conn, 'SELECT id FROM job')
    make_stuck(conn, job_id, minutes=60)

    assert send.release_stuck(conn) == 0
    assert job_state(conn, job_id)['status'] == 'running'


def test_crash_after_sending_does_not_send_twice(send, conn, imap, smtp):
    """O processo caiu depois de enviar: o trabalho volta, acha o e-mail em enviados e só marca sent."""
    message_id, job_id = reply_ready(conn)
    make_stuck(conn, job_id, minutes=16)
    imap.sent_ids.add(REPLY_ID)  # o e-mail saiu antes de o processo cair

    send.release_stuck(conn)
    conn.execute('UPDATE job SET run_after = now() WHERE id = %s', (job_id,))
    send.send_next(conn, smtp, imap, FROM)

    assert smtp.sent == []
    assert delivery(conn, message_id) == ('sent', True)
    assert job_state(conn, job_id)['status'] == 'done'


def test_two_processes_releasing_the_same_stuck_job_count_one_attempt(send, conn, other_conn, monkeypatch):
    """Dois processos liberando ao mesmo tempo: o travado conta UMA tentativa (o outro pula a linha, SKIP LOCKED)."""
    _, job_id = reply_ready(conn)
    make_stuck(conn, job_id, minutes=16)
    other_conn.execute("SET lock_timeout = '2s'")  # se o outro esperar a trava em vez de pular, falha em 2 s
    real_release = send.release_stuck
    others = []

    def release_with_another_process(connection):
        # No meio da liberação deste processo, outro processo do mailer roda a dele.
        if connection is conn and not others:
            original = conn.execute

            def execute(query, *args, **kwargs):
                # Logo antes de este processo atualizar o job, o outro tenta liberar o mesmo job.
                if not others and 'UPDATE job' in str(query):
                    others.append(real_release(other_conn))
                return original(query, *args, **kwargs)

            monkeypatch.setattr(conn, 'execute', execute)
        return real_release(connection)

    release_with_another_process(conn)

    assert others == [0]
    assert job_state(conn, job_id)['attempts'] == 1
