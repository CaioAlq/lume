# Leitura da caixa: um ciclo busca os e-mails novos por IMAP e passa cada um ao recebimento.
# Regras em docs/data-model/flows.md ("Ler a caixa").
import imaplib
import logging
import re
from collections.abc import Iterable
from datetime import date, timedelta

import psycopg

from mailer.ingest import extract_ids, ingest

logger = logging.getLogger(__name__)

WINDOW_DAYS = 7

# O IMAP exige o mês em inglês, com a primeira letra maiúscula, seja qual for o idioma do sistema.
MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
HEADER_ITEM = '(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])'
FULL_ITEM = '(BODY.PEEK[])'


def _imap_date(day: date) -> str:
    return f'{day.day}-{MONTHS[day.month - 1]}-{day.year}'


def _check(status: str, data, what: str) -> None:
    if status != 'OK':
        raise imaplib.IMAP4.error(f'{what} falhou: {status} {data!r}')


def _responses(data):
    """Os pares (metadado, corpo) de uma resposta de FETCH, ignorando os ')' soltos."""
    return [item for item in data if isinstance(item, tuple)]


def _header_message_ids(imap, uids: list[int]) -> dict[int, str | None]:
    """Message-ID de cada uid, lido só dos cabeçalhos (BODY.PEEK, sem marcar como lido)."""
    if not uids:
        return {}
    status, data = imap.uid('FETCH', ','.join(str(uid) for uid in uids), HEADER_ITEM)
    _check(status, data, 'FETCH do cabeçalho')

    message_ids: dict[int, str | None] = {uid: None for uid in uids}
    for meta, payload in _responses(data):
        match = re.search(rb'UID (\d+)', meta)
        if match is None:
            continue
        ids = extract_ids(payload.decode('utf-8', errors='replace'))
        message_ids[int(match.group(1))] = ids[0] if ids else None
    return message_ids


def _download_whole(imap, uid: int) -> bytes:
    status, data = imap.uid('FETCH', str(uid), FULL_ITEM)
    _check(status, data, f'FETCH do e-mail uid {uid}')
    responses = _responses(data)
    if not responses:
        raise imaplib.IMAP4.error(f'FETCH do e-mail uid {uid} sem corpo')
    return responses[0][1]


def fetch_new(imap, conn: psycopg.Connection, own_addresses: Iterable[str], today: date) -> int:
    """Um ciclo de leitura. `imap` é a conexão IMAP já logada (imaplib.IMAP4_SSL ou FakeImap).

    Devolve quantos e-mails foram baixados inteiros, mesmo os que falharam ao gravar.
    """
    status, data = imap.select('INBOX', readonly=True)
    _check(status, data, 'SELECT da INBOX')

    since = today - timedelta(days=WINDOW_DAYS)
    status, data = imap.uid('SEARCH', 'SINCE', _imap_date(since))
    _check(status, data, 'SEARCH')
    raw_uids = (data[0] or b'') if data else b''
    uids = sorted(int(uid) for uid in raw_uids.split())
    if not uids:
        return 0

    message_ids = _header_message_ids(imap, uids)
    own = list(own_addresses)
    downloaded = 0

    # Em ordem crescente de uid (a ordem de chegada): a resposta acha o ticket do original.
    for uid in uids:
        message_id = message_ids[uid]
        if message_id is not None:
            already = conn.execute(
                'SELECT 1 FROM message WHERE message_id_header = %s', (message_id,)
            ).fetchone()
            if already is not None:
                continue

        downloaded += 1
        try:
            raw = _download_whole(imap, uid)
            ingest(conn, raw, own)
        except Exception:
            # Um e-mail com problema não para o ciclo; ele é tentado de novo no próximo.
            logger.error('falha ao ler o e-mail uid %s', uid, exc_info=True)

    return downloaded
