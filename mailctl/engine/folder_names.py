"""The names mail servers give their special folders, by language.

Exchange makes Inbox, Sent Items and the rest in the mailbox's own language,
and Apple Mail shows those names. When Accounts4 does not say which folder is
which, MailCTL goes by name, so it has to know the translations.

An account's language is the language of its inbox. Some accounts also hold
English folders another app made (an empty `Archive` beside a full
`Archiveren`); names in the account's own language come first.
"""

from __future__ import annotations

import unicodedata
from typing import Iterable, Mapping

# English names. `INBOX` is also what every IMAP server calls the inbox, so an
# English inbox says nothing about the language of the other folders.
ENGLISH: dict[str, tuple[str, ...]] = {
    "inbox": ("inbox",),
    "drafts": ("drafts",),
    "sent": ("sent messages", "sent mail", "sent items", "sent"),
    "junk": ("junk", "spam", "junk email", "junk e-mail"),
    "trash": ("deleted messages", "deleted items", "trash", "bin"),
    "archive": ("archive",),
    "all-mail": ("all mail",),
    "outbox": ("outbox",),
    "send-later": ("sendlater", "send later"),
}


def fold(name: str) -> str:
    """A folder name as these tables hold it: composed accents, straight apostrophes, no case."""
    return unicodedata.normalize("NFC", name.strip()).replace("\u2019", "'").casefold()


# Exchange's names, from Microsoft's localized support pages and the tables that
# other Exchange software carries. For each role the likeliest name comes first.
# Archive is the least certain: the support pages use a noun (`Archief`) where a
# real mailbox can have a verb (`Archiveren`). The verb has been seen in Dutch,
# Norwegian, Spanish and German and is assumed elsewhere; it comes first because a
# person seldom names a folder with one.
LANGUAGES: dict[str, dict[str, tuple[str, ...]]] = {
    "nl": {  # Dutch
        "inbox": ("Postvak IN",), "drafts": ("Concepten",), "sent": ("Verzonden items",),
        "junk": ("Ongewenste e-mail",), "trash": ("Verwijderde items",), "archive": ("Archiveren", "Archief"),
        "outbox": ("Postvak UIT",),
    },
    "de": {  # German
        "inbox": ("Posteingang",), "drafts": ("Entwürfe",), "sent": ("Gesendete Elemente",),
        "junk": ("Junk-E-Mail",), "trash": ("Gelöschte Elemente",), "archive": ("Archivieren", "Archiv"),
        "outbox": ("Postausgang",),
    },
    "fr": {  # French
        "inbox": ("Boîte de réception",), "drafts": ("Brouillons",), "sent": ("Éléments envoyés",),
        "junk": ("Courrier indésirable", "Courrier indésirables"), "trash": ("Éléments supprimés",),
        "archive": ("Archiver", "Archive"), "outbox": ("Boîte d'envoi",),
    },
    "es": {  # Spanish
        "inbox": ("Bandeja de entrada",), "drafts": ("Borradores",), "sent": ("Elementos enviados",),
        "junk": ("Correo no deseado",), "trash": ("Elementos eliminados",), "archive": ("Archivar", "Archivo"),
        "outbox": ("Bandeja de salida",),
    },
    "it": {  # Italian
        "inbox": ("Posta in arrivo",), "drafts": ("Bozze",), "sent": ("Posta inviata",),
        "junk": ("Posta indesiderata",), "trash": ("Posta eliminata",), "archive": ("Archivia", "Archivio"),
        "outbox": ("Posta in uscita",),
    },
    "pt-BR": {  # Portuguese (Brazil)
        "inbox": ("Caixa de Entrada",), "drafts": ("Rascunhos",), "sent": ("Itens Enviados",),
        "junk": ("Lixo Eletrônico",), "trash": ("Itens Excluídos",),
        "archive": ("Arquivo Morto", "Arquivar", "Arquivo"), "outbox": ("Caixa de Saída",),
    },
    "pt-PT": {  # Portuguese (Portugal)
        "inbox": ("Caixa de Entrada",), "drafts": ("Rascunhos",), "sent": ("Itens Enviados",),
        "junk": ("E-mail de Lixo", "Email de Lixo"), "trash": ("Itens Eliminados",),
        "archive": ("Arquivar", "Arquivo"), "outbox": ("A Enviar",),
    },
    "da": {  # Danish
        "inbox": ("Indbakke",), "drafts": ("Kladder",), "sent": ("Sendt post",),
        "junk": ("Uønsket mail", "Uønsket e-mail"), "trash": ("Slettet post",),
        "archive": ("Arkiver", "Arkiv"), "outbox": ("Udbakke",),
    },
    "sv": {  # Swedish
        "inbox": ("Inkorgen", "Inkorg"), "drafts": ("Utkast",), "sent": ("Skickat",), "junk": ("Skräppost",),
        "trash": ("Borttaget", "Borttagna objekt"), "archive": ("Arkivera", "Arkiv"),
        "outbox": ("Utkorgen", "Utkorg"),
    },
    "nb": {  # Norwegian (Bokmål)
        "inbox": ("Innboks",), "drafts": ("Kladd", "Kladder"), "sent": ("Sendte elementer",),
        "junk": ("Søppelpost",), "trash": ("Slettede elementer",), "archive": ("Arkiver", "Arkiv"),
        "outbox": ("Utboks",),
    },
    "nn": {  # Norwegian (Nynorsk)
        "inbox": ("Innboks",), "drafts": ("Kladdar",), "sent": ("Sende element",), "junk": ("Søppelpost",),
        "trash": ("Sletta element",), "outbox": ("Utboks",),
    },
    "fi": {  # Finnish
        "inbox": ("Saapuneet",), "drafts": ("Luonnokset",), "sent": ("Lähetetyt",), "junk": ("Roskaposti",),
        "trash": ("Poistetut",), "archive": ("Arkistoi", "Arkisto"), "outbox": ("Lähtevät",),
    },
    "pl": {  # Polish
        "inbox": ("Skrzynka odbiorcza",), "drafts": ("Wersje robocze",), "sent": ("Elementy wysłane",),
        "junk": ("Wiadomości-śmieci",), "trash": ("Elementy usunięte",), "archive": ("Archiwizuj", "Archiwum"),
        "outbox": ("Skrzynka nadawcza",),
    },
    "cs": {  # Czech
        "inbox": ("Doručená pošta",), "drafts": ("Koncepty",), "sent": ("Odeslaná pošta",),
        "junk": ("Nevyžádaná pošta",), "trash": ("Odstraněná pošta",), "archive": ("Archivovat", "Archiv"),
        "outbox": ("Odchozí pošta",),
    },
    "sk": {  # Slovak
        "inbox": ("Doručená pošta",), "drafts": ("Koncepty",), "sent": ("Odoslaná pošta",),
        "junk": ("Nevyžiadaná pošta",), "trash": ("Odstránené položky",), "archive": ("Archivovať", "Archív"),
        "outbox": ("Pošta na odoslanie",),
    },
    "hu": {  # Hungarian
        "inbox": ("Beérkezett üzenetek",), "drafts": ("Piszkozatok",), "sent": ("Elküldött elemek",),
        "junk": ("Levélszemét",), "trash": ("Törölt elemek",), "archive": ("Archiválás", "Archívum"),
        "outbox": ("Kimenő levelek",),
    },
    "ro": {  # Romanian
        "inbox": ("Inbox",), "drafts": ("Schițe", "Schiţe"), "sent": ("Elemente trimise",),
        "junk": ("E-mail nedorit",), "trash": ("Elemente șterse", "Elemente şterse"), "archive": ("Arhivă",),
        "outbox": ("Outbox",),
    },
    "tr": {  # Turkish
        "inbox": ("Gelen Kutusu",), "drafts": ("Taslaklar",), "sent": ("Gönderilmiş Öğeler",),
        "junk": ("Gereksiz E-posta",), "trash": ("Silinmiş Öğeler",), "archive": ("Arşivle", "Arşiv"),
        "outbox": ("Giden Kutusu",),
    },
    "el": {  # Greek
        "inbox": ("Εισερχόμενα",), "drafts": ("Πρόχειρα",), "sent": ("Απεσταλμένα",),
        "junk": ("Ανεπιθύμητη αλληλογραφία", "Ανεπιθύμητα email"), "trash": ("Διαγραμμένα",),
        "archive": ("Αρχειοθήκη",), "outbox": ("Εξερχόμενα",),
    },
    "ru": {  # Russian
        "inbox": ("Входящие",), "drafts": ("Черновики",), "sent": ("Отправленные", "Отправленные элементы"),
        "junk": ("Нежелательная почта",), "trash": ("Удаленные", "Удаленные элементы"),
        "archive": ("Архивировать", "Архив"), "outbox": ("Исходящие",),
    },
    "uk": {  # Ukrainian
        "inbox": ("Вхідні",), "drafts": ("Чернетки",), "sent": ("Надіслані", "Надіслані елементи"),
        "junk": ("Небажана пошта",), "trash": ("Видалені", "Видалені елементи"), "archive": ("Архів",),
        "outbox": ("Вихідні",),
    },
    "ja": {  # Japanese
        "inbox": ("受信トレイ",), "drafts": ("下書き",), "sent": ("送信済みアイテム",), "junk": ("迷惑メール",),
        "trash": ("削除済みアイテム",), "archive": ("アーカイブ",), "outbox": ("送信トレイ",),
    },
    "ko": {  # Korean
        "inbox": ("받은 편지함",), "drafts": ("임시 보관함",), "sent": ("보낸 편지함",), "junk": ("정크 메일",),
        "trash": ("지운 편지함",), "archive": ("보관",), "outbox": ("보낼 편지함",),
    },
    "zh-Hans": {  # Chinese (Simplified)
        "inbox": ("收件箱",), "drafts": ("草稿",), "sent": ("已发送邮件",), "junk": ("垃圾邮件",), "trash": ("已删除邮件",),
        "archive": ("存档",), "outbox": ("发件箱",),
    },
    "zh-Hant": {  # Chinese (Traditional)
        "inbox": ("收件匣",), "drafts": ("草稿",), "sent": ("寄件備份",), "junk": ("垃圾郵件",), "trash": ("刪除的郵件",),
        "archive": ("封存",), "outbox": ("寄件匣",),
    },
    "he": {  # Hebrew
        "inbox": ("תיבת דואר נכנס",), "drafts": ("טיוטות",), "sent": ("פריטים שנשלחו",), "junk": ("דואר זבל",),
        "trash": ("פריטים שנמחקו",), "archive": ("ארכיון",), "outbox": ("תיבת דואר יוצא",),
    },
    "ar": {  # Arabic
        "inbox": ("علبة الوارد",), "drafts": ("المسودات",), "sent": ("العناصر المرسلة",),
        "junk": ("البريد الإلكتروني غير الهام", "بريد إلكتروني غير هام"), "trash": ("العناصر المحذوفة",),
        "archive": ("أرشيف", "الأرشيف"), "outbox": ("علبة الصادر",),
    },
    "ca": {  # Catalan
        "inbox": ("Safata d'entrada",), "drafts": ("Esborranys",), "sent": ("Elements enviats",),
        "junk": ("Correu brossa",), "trash": ("Elements suprimits",), "outbox": ("Safata de sortida",),
    },
    "hr": {  # Croatian
        "inbox": ("Ulazna pošta",), "drafts": ("Skice",), "sent": ("Poslane stavke",),
        "junk": ("Bezvrijedna e-pošta",), "trash": ("Izbrisane stavke",), "archive": ("Arhiva",),
        "outbox": ("Izlazna pošta",),
    },
}

_TABLES = [{role: tuple(map(fold, names)) for role, names in table.items()} for table in LANGUAGES.values()]


def role_for(candidates: Iterable[str], table: Mapping[str, Iterable[str]]) -> str | None:
    """The role one of these names has in a table, or None."""
    folded = {fold(name) for name in candidates}
    return next((role for role, names in table.items() if not folded.isdisjoint(names)), None)


def languages_of(names: Iterable[str]) -> list[Mapping[str, tuple[str, ...]]]:
    """The tables whose inbox is among an account's folder names.

    More than one when languages share the name, as Czech and Slovak do.
    """
    folded = {fold(name) for name in names}
    return [table for table in _TABLES if not folded.isdisjoint(table["inbox"])]


def names_in_any_language(role: str) -> frozenset[str]:
    """Every name the role has, folded. For refusing a folder, not for choosing one."""
    return frozenset(ENGLISH.get(role, ())).union(*(table.get(role, ()) for table in _TABLES))
