# Apoio aos testes: um SMTP falso, no lugar do smtplib.SMTP_SSL do Gmail.
# Guarda cada e-mail como ele sairia (bytes lidos de volta), para o teste conferir o que foi de fato enviado.
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser


class FakeSmtp:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []   # o que saiu, na ordem
        self.error: Exception | None = None  # se preenchido, send_message levanta este erro e nada sai
        self.on_send = None                  # chamado com o e-mail antes de enviar (para olhar o banco nessa hora)

    def send_message(self, msg: EmailMessage, from_addr=None, to_addrs=None, **kwargs) -> dict:
        if self.on_send is not None:
            self.on_send(msg)
        if self.error is not None:
            raise self.error
        self.sent.append(BytesParser(policy=policy.default).parsebytes(msg.as_bytes()))
        return {}
