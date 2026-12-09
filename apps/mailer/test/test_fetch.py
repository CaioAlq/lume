# Especifica a leitura da caixa (docs/data-model/flows.md, "Ler a caixa").
import imaplib
import importlib
import locale
import logging
from datetime import date

import pytest

from fake_imap import FakeImap
from helpers import OWN, count, make_email, rows
from mailer.ingest import ingest

TODAY = date(2026, 12, 3)


@pytest.fixture
def fetch():
    """O módulo testado. Importado aqui, e não no topo, para que enquanto ele não existir cada
    teste falhe sozinho e os testes do ingest continuem rodando."""
    return importlib.import_module('mailer.fetch')


@pytest.fixture
def imap():
    return FakeImap()


def message_ids(conn):
    return sorted(r[0] for r in rows(conn, 'SELECT message_id_header FROM message'))


# --- o que é lido ----------------------------------------------------------------------


def test_window_is_seven_days(fetch):
    """A janela de leitura é de 7 dias."""
    assert fetch.WINDOW_DAYS == 7


def test_new_emails_are_recorded(fetch, conn, imap):
    """Os e-mails novos da caixa viram mensagens no banco."""
    imap.add(11, make_email(message_id='<a1@cliente.test>'), TODAY)
    imap.add(12, make_email(from_='bia@cliente.test', message_id='<b1@cliente.test>'), TODAY)

    downloaded = fetch.fetch_new(imap, conn, OWN, TODAY)

    assert downloaded == 2
    assert message_ids(conn) == ['<a1@cliente.test>', '<b1@cliente.test>']
    assert count(conn, 'ticket') == 2


def test_opens_inbox_read_only(fetch, conn, imap):
    """A INBOX é aberta só para leitura."""
    fetch.fetch_new(imap, conn, OWN, TODAY)

    assert imap.commands[0] == ('SELECT', 'INBOX', True)


def test_searches_since_today_minus_window(fetch, conn, imap):
    """Busca desde hoje menos 7 dias; o mais antigo que isso fica de fora."""
    imap.add(10, make_email(message_id='<velho@cliente.test>'), date(2026, 11, 25))
    imap.add(11, make_email(message_id='<limite@cliente.test>'), date(2026, 11, 26))

    fetch.fetch_new(imap, conn, OWN, TODAY)

    assert ('SEARCH', date(2026, 11, 26)) in imap.commands
    assert message_ids(conn) == ['<limite@cliente.test>']


def test_search_date_month_is_english_whatever_the_locale(fetch, conn, imap):
    """O mês da data do SEARCH vai em inglês, seja qual for o idioma do sistema."""
    previous = locale.setlocale(locale.LC_TIME)
    try:
        locale.setlocale(locale.LC_TIME, 'pt_BR.UTF-8')
    except locale.Error:
        pytest.skip('locale pt_BR.UTF-8 não instalado')
    try:
        # 3 de fevereiro: em português o mês seria "fev", que o IMAP não aceita.
        fetch.fetch_new(imap, conn, OWN, date(2026, 2, 10))
    finally:
        locale.setlocale(locale.LC_TIME, previous)

    assert ('SEARCH', date(2026, 2, 3)) in imap.commands


def test_empty_search_fetches_nothing(fetch, conn, imap):
    """Busca vazia não baixa nada."""
    assert fetch.fetch_new(imap, conn, OWN, TODAY) == 0
    assert [c for c in imap.commands if c[0] == 'FETCH'] == []


def test_search_error_raises(fetch, conn, imap):
    """Resposta diferente de OK no SEARCH levanta erro."""
    imap.add(11, make_email(), TODAY)
    imap.search_status = 'NO'

    with pytest.raises(imaplib.IMAP4.error):
        fetch.fetch_new(imap, conn, OWN, TODAY)


def test_fetch_error_raises(fetch, conn, imap):
    """Resposta diferente de OK no FETCH dos cabeçalhos levanta erro."""
    imap.add(11, make_email(), TODAY)
    imap.fetch_status = 'NO'

    with pytest.raises(imaplib.IMAP4.error):
        fetch.fetch_new(imap, conn, OWN, TODAY)


# --- só baixa inteiro o que é novo -----------------------------------------------------


def test_second_cycle_downloads_nothing_whole(fetch, conn, imap):
    """No segundo ciclo só os cabeçalhos são baixados; nada inteiro."""
    imap.add(11, make_email(message_id='<a1@cliente.test>'), TODAY)
    fetch.fetch_new(imap, conn, OWN, TODAY)
    imap.commands.clear()

    assert fetch.fetch_new(imap, conn, OWN, TODAY) == 0
    assert imap.header_fetches() == [11]
    assert imap.full_fetches() == []
    assert count(conn, 'message') == 1


def test_email_already_in_database_is_not_downloaded_whole(fetch, conn, imap):
    """E-mail que já está no banco não é baixado inteiro."""
    raw = make_email(message_id='<a1@cliente.test>')
    ingest(conn, raw, OWN)
    imap.add(11, raw, TODAY)
    imap.add(12, make_email(message_id='<a2@cliente.test>'), TODAY)

    assert fetch.fetch_new(imap, conn, OWN, TODAY) == 1
    assert imap.full_fetches() == [12]


def test_message_id_header_is_read_like_ingest_reads_it(fetch, conn, imap):
    """O Message-ID do cabeçalho é lido como o recebimento lê (dobrado, em minúsculas)."""
    # Nome em minúsculas, valor na linha de baixo (cabeçalho dobrado) e comentário depois do id.
    raw = (
        b'From: ana@cliente.test\r\nTo: suporte@lume.test\r\nSubject: Oi\r\n'
        b'Message-Id:\r\n <dobrado@cliente.test> (enviado pelo celular)\r\n'
        b'\r\nCorpo\r\n'
    )
    ingest(conn, raw, OWN)
    imap.add(11, raw, TODAY)

    assert fetch.fetch_new(imap, conn, OWN, TODAY) == 0
    assert imap.full_fetches() == []
    assert message_ids(conn) == ['<dobrado@cliente.test>']


def test_email_without_message_id_is_downloaded_every_cycle_but_recorded_once(fetch, conn, imap):
    """E-mail sem Message-ID é baixado todo ciclo, mas gravado uma vez só."""
    imap.add(11, make_email(message_id=None), TODAY)

    assert fetch.fetch_new(imap, conn, OWN, TODAY) == 1
    assert fetch.fetch_new(imap, conn, OWN, TODAY) == 1
    assert imap.full_fetches() == [11, 11]
    assert count(conn, 'message') == 1


def test_email_from_lume_is_not_recorded(fetch, conn, imap):
    """E-mail enviado pelo próprio Lume não é gravado."""
    imap.add(11, make_email(from_='suporte@lume.test', message_id='<l1@lume.test>'), TODAY)

    fetch.fetch_new(imap, conn, OWN, TODAY)

    assert count(conn, 'message') == 0


def test_own_addresses_can_be_a_generator(fetch, conn, imap):
    """Os endereços do Lume podem vir de um gerador (lidos uma vez só)."""
    # Um gerador acaba na primeira leitura: sem guardar a lista, o segundo e-mail do Lume seria gravado.
    imap.add(11, make_email(from_='suporte@lume.test', message_id='<l1@lume.test>'), TODAY)
    imap.add(12, make_email(from_='suporte@lume.test', message_id='<l2@lume.test>'), TODAY)

    fetch.fetch_new(imap, conn, (address for address in OWN), TODAY)

    assert count(conn, 'message') == 0


# --- ordem ----------------------------------------------------------------------------


def test_emails_are_recorded_in_uid_order(fetch, conn, imap):
    """Os e-mails são gravados em ordem de uid: a resposta acha o ticket do original."""
    # A resposta (uid maior) aparece antes no SEARCH. Gravada antes do original, viraria outro ticket.
    reply = make_email(message_id='<a2@cliente.test>', in_reply_to='<a1@cliente.test>', subject='Re: Ajuda')
    imap.add(20, reply, TODAY)
    imap.add(10, make_email(message_id='<a1@cliente.test>', subject='Ajuda'), TODAY)

    fetch.fetch_new(imap, conn, OWN, TODAY)

    assert imap.full_fetches() == [10, 20]
    assert count(conn, 'ticket') == 1
    assert count(conn, 'message') == 2


# --- erro num e-mail -------------------------------------------------------------------


def test_error_in_one_email_does_not_stop_the_others(fetch, conn, imap, monkeypatch, caplog):
    """Erro ao gravar um e-mail vai para o log e não para os outros; o próximo ciclo tenta de novo."""
    real_ingest = fetch.ingest

    def flaky_ingest(conn, raw, own):
        if b'quebrado' in raw:
            raise ValueError('e-mail quebrado')
        return real_ingest(conn, raw, own)

    monkeypatch.setattr(fetch, 'ingest', flaky_ingest)
    imap.add(11, make_email(message_id='<q1@cliente.test>', body='e-mail quebrado'), TODAY)
    imap.add(12, make_email(message_id='<b1@cliente.test>'), TODAY)

    with caplog.at_level(logging.ERROR):
        downloaded = fetch.fetch_new(imap, conn, OWN, TODAY)

    assert downloaded == 2
    assert message_ids(conn) == ['<b1@cliente.test>']
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert '11' in record.getMessage()
    assert record.exc_info is not None

    # No ciclo seguinte, com o problema resolvido, o e-mail que falhou é gravado.
    monkeypatch.setattr(fetch, 'ingest', real_ingest)
    assert fetch.fetch_new(imap, conn, OWN, TODAY) == 1
    assert message_ids(conn) == ['<b1@cliente.test>', '<q1@cliente.test>']


def test_download_error_in_one_email_does_not_stop_the_others(fetch, conn, imap, caplog):
    """Erro ao baixar um e-mail vai para o log e não para os outros."""
    imap.add(11, make_email(message_id='<q1@cliente.test>'), TODAY)
    imap.add(12, make_email(message_id='<b1@cliente.test>'), TODAY)
    imap.broken.add(11)

    with caplog.at_level(logging.ERROR):
        downloaded = fetch.fetch_new(imap, conn, OWN, TODAY)

    assert downloaded == 2
    assert message_ids(conn) == ['<b1@cliente.test>']
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert '11' in record.getMessage()
