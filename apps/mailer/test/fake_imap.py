# Apoio aos testes: uma caixa IMAP falsa, no lugar do imaplib.IMAP4_SSL do Gmail.
# Responde a select(), list() e uid() no mesmo formato do imaplib e recusa o que a leitura não pode fazer:
# abrir a caixa para escrita ou baixar sem PEEK (as duas coisas marcam o e-mail como lido).
# Tem também a pasta de enviados, que o envio consulta para não mandar o mesmo e-mail duas vezes.
import imaplib
import re
from datetime import date, datetime

MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
HEADER_ITEM = 'BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]'
FULL_ITEM = 'BODY.PEEK[]'


class FakeImap:
    def __init__(self) -> None:
        self.messages: dict[int, tuple[date, bytes]] = {}  # uid -> (data de chegada, bytes do e-mail)
        self.order: list[int] = []                         # ordem em que o SEARCH devolve os uids
        self.selected: tuple[str, bool] | None = None      # (caixa, readonly)
        self.commands: list[tuple] = []                    # tudo o que foi pedido, na ordem
        self.search_status = 'OK'
        self.fetch_status = 'OK'
        self.broken: set[int] = set()                      # uids cujo download inteiro responde NO
        # Pasta de enviados. O Gmail traduz o nome para o idioma da conta: só o atributo \Sent é fixo.
        self.sent_folder = '[Gmail]/E-mails enviados'
        self.sent_ids: set[str] = set()                    # Message-IDs que estão em enviados
        self.list_status = 'OK'

    # --- preparo dos testes ---

    def add(self, uid: int, raw: bytes, arrived: date) -> None:
        self.messages[uid] = (arrived, raw)
        self.order.append(uid)

    def full_fetches(self) -> list[int]:
        """Uids baixados inteiros (BODY.PEEK[]), na ordem."""
        return [uid for kind, uid in self._fetched() if kind == 'full']

    def header_fetches(self) -> list[int]:
        return [uid for kind, uid in self._fetched() if kind == 'header']

    def _fetched(self):
        for command in self.commands:
            if command[0] == 'FETCH':
                for uid in command[1]:
                    yield command[2], uid

    # --- a parte que imita o imaplib ---

    def list(self, directory: str = '""', pattern: str = '*'):
        self.commands.append(('LIST',))
        if self.list_status != 'OK':
            return self.list_status, [b'[UNAVAILABLE] caixa fora do ar']
        return 'OK', [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasChildren \\Noselect) "/" "[Gmail]"',
            b'(\\All \\HasNoChildren) "/" "[Gmail]/Todos os e-mails"',
            b'(\\Drafts \\HasNoChildren) "/" "[Gmail]/Rascunhos"',
            f'(\\HasNoChildren \\Sent) "/" "{self.sent_folder}"'.encode(),
        ]

    def select(self, mailbox: str = 'INBOX', readonly: bool = False):
        # O imaplib manda o nome como veio: nome com espaço precisa ir entre aspas, senão o servidor recusa.
        if ' ' in mailbox and not (mailbox.startswith('"') and mailbox.endswith('"')):
            raise imaplib.IMAP4.error(f'SELECT recusado (BAD): nome com espaço sem aspas: {mailbox!r}')
        mailbox = mailbox.strip('"')
        self.selected = (mailbox, readonly)
        self.commands.append(('SELECT', mailbox, readonly))
        return 'OK', [str(len(self.messages)).encode()]

    def uid(self, command: str, *args):
        if self.selected is None:
            raise imaplib.IMAP4.error('uid() antes de select()')
        command = command.upper()
        args = [a.decode() if isinstance(a, bytes) else a for a in args if a is not None]
        if command == 'SEARCH':
            return self._search(args)
        if command == 'FETCH':
            return self._fetch(args)
        raise imaplib.IMAP4.error(f'comando não esperado na leitura: UID {command}')

    def _search(self, args):
        criteria = ' '.join(args).strip().strip('()').strip()
        header = re.fullmatch(r'HEADER "?Message-ID"? "?(<[^>"]+>)"?', criteria, re.IGNORECASE)
        if header:
            return self._search_sent(header.group(1))
        match = re.fullmatch(r'SINCE "?(\d{1,2})-([A-Za-z]{3})-(\d{4})"?', criteria, re.IGNORECASE)
        if not match:
            raise imaplib.IMAP4.error(f'SEARCH não esperado: {criteria!r}')
        day, month, year = match.groups()
        if month not in MONTHS:  # o IMAP exige o mês em inglês, com a primeira letra maiúscula
            raise imaplib.IMAP4.error(f'mês inválido no SEARCH: {month!r}')
        since = date(int(year), MONTHS.index(month) + 1, int(day))
        self.commands.append(('SEARCH', since))
        if self.search_status != 'OK':
            return self.search_status, [b'[UNAVAILABLE] caixa fora do ar']
        uids = [uid for uid in self.order if self.messages[uid][0] >= since]
        return 'OK', [' '.join(str(uid) for uid in uids).encode()]

    def _search_sent(self, message_id: str):
        mailbox = self.selected[0]
        self.commands.append(('SEARCH HEADER', mailbox, message_id))
        found = mailbox == self.sent_folder and message_id in self.sent_ids
        return 'OK', [b'1' if found else b'']

    def _fetch(self, args):
        if len(args) != 2:
            raise imaplib.IMAP4.error(f'FETCH não esperado: {args!r}')
        uid_set, items = args
        item = ' '.join(items.strip().strip('()').split()).upper()
        if item == HEADER_ITEM:
            kind = 'header'
        elif item == FULL_ITEM:
            kind = 'full'
        else:
            raise imaplib.IMAP4.error(f'FETCH não esperado (sem PEEK o e-mail vira lido): {items!r}')
        uids = self._uid_set(uid_set)
        self.commands.append(('FETCH', uids, kind))
        if self.fetch_status != 'OK':
            return self.fetch_status, [b'[UNAVAILABLE] caixa fora do ar']
        if kind == 'full' and self.broken & set(uids):
            return 'NO', [b'[UNAVAILABLE] falha ao ler a mensagem']

        data: list = []
        for seq, uid in enumerate(sorted(self.messages), start=1):
            if uid not in uids:
                continue
            raw = self.messages[uid][1]
            if kind == 'header':
                payload = _message_id_lines(raw) + b'\r\n'
                name = 'BODY[HEADER.FIELDS (MESSAGE-ID)]'
            else:
                payload = raw
                name = 'BODY[]'
            data.append((f'{seq} (UID {uid} {name} {{{len(payload)}}}'.encode(), payload))
            data.append(b')')
        return 'OK', data

    def _uid_set(self, uid_set: str) -> list[int]:
        uids: list[int] = []
        for part in str(uid_set).split(','):
            if ':' in part:
                low, high = part.split(':')
                last = max(self.messages, default=0)
                low_n, high_n = int(low), (last if high == '*' else int(high))
                uids.extend(u for u in sorted(self.messages) if low_n <= u <= high_n)
            else:
                uids.append(int(part))
        return uids


def _message_id_lines(raw: bytes) -> bytes:
    """As linhas do cabeçalho Message-ID (com as dobras), como o servidor devolve em HEADER.FIELDS."""
    head = raw.replace(b'\r\n', b'\n').split(b'\n\n', 1)[0].split(b'\n')
    out: list[bytes] = []
    keep = False
    for line in head:
        if line[:1] in (b' ', b'\t'):
            if keep:
                out.append(line)
            continue
        keep = line.split(b':', 1)[0].strip().lower() == b'message-id'
        if keep:
            out.append(line)
    return b''.join(line + b'\r\n' for line in out)

