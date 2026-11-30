"""What Discover writes into Navidrome, in the listener's language.

Playlist titles and descriptions end up in Navidrome and every Subsonic app,
far away from Nightshift's own translations, so they are decided here: in the
language the playlist was created in (the page's language at that moment).
Claude is asked to write its title and description in the same language.
"""
from __future__ import annotations

LANGS = ("de", "en", "es", "fr", "ja", "pl", "ru")

TEXT = {
    "de": {
        "fam.Classical & Film": "Klassik & Film",
        "fam.Other": "Sonstiges",
        "language": "German",
        "title.genre": "Top {genre} für dich",
        "title.monthly": "Dein Monatsmix",
        "title.weekly": "Deine Wochenentdeckungen",
        "title.rediscover": "Wiederentdeckt",
        "title.rotation": "Gerade in Dauerschleife",
        "note.rediscover": "Songs, die du früher oft gehört hast und schon lange nicht mehr",
        "note.rotation": "Deine meistgehörten Songs der letzten 30 Tage",
        "by.once": "Zusammengestellt von Nightshift.",
        "by.weekly": "Jede Woche neu zusammengestellt von Nightshift.",
        "by.monthly": "Jeden Monat neu zusammengestellt von Nightshift.",
    },
    "en": {
        "fam.Classical & Film": "Classical & Film",
        "fam.Other": "Other",
        "language": "English",
        "title.genre": "Top {genre} for you",
        "title.monthly": "Your monthly mix",
        "title.weekly": "Your weekly discoveries",
        "title.rediscover": "Rediscovered",
        "title.rotation": "On repeat",
        "note.rediscover": "Songs you used to play a lot and haven't heard in a long time",
        "note.rotation": "Your most played songs of the last 30 days",
        "by.once": "Put together by Nightshift.",
        "by.weekly": "Put together anew every week by Nightshift.",
        "by.monthly": "Put together anew every month by Nightshift.",
    },
    "es": {
        "fam.Classical & Film": "Clásica y cine",
        "fam.Other": "Otros",
        "language": "Spanish",
        "title.genre": "Lo mejor de {genre} para ti",
        "title.monthly": "Tu mix del mes",
        "title.weekly": "Tus descubrimientos de la semana",
        "title.rediscover": "Redescubiertas",
        "title.rotation": "En bucle",
        "note.rediscover": "Canciones que escuchabas mucho y que hace tiempo que no suenan",
        "note.rotation": "Tus canciones más escuchadas de los últimos 30 días",
        "by.once": "Creada por Nightshift.",
        "by.weekly": "Nightshift la renueva cada semana.",
        "by.monthly": "Nightshift la renueva cada mes.",
    },
    "fr": {
        "fam.Classical & Film": "Classique & film",
        "fam.Other": "Autres",
        "language": "French",
        "title.genre": "Top {genre} pour toi",
        "title.monthly": "Ton mix du mois",
        "title.weekly": "Tes découvertes de la semaine",
        "title.rediscover": "Redécouvertes",
        "title.rotation": "En boucle",
        "note.rediscover": "Des titres que tu écoutais souvent et que tu n'as pas entendus depuis longtemps",
        "note.rotation": "Tes titres les plus écoutés des 30 derniers jours",
        "by.once": "Composée par Nightshift.",
        "by.weekly": "Renouvelée chaque semaine par Nightshift.",
        "by.monthly": "Renouvelée chaque mois par Nightshift.",
    },
    "ja": {
        "fam.Classical & Film": "クラシック&映画音楽",
        "fam.Other": "その他",
        "language": "Japanese",
        "title.genre": "あなたへの{genre}トップ",
        "title.monthly": "今月のミックス",
        "title.weekly": "今週の発見",
        "title.rediscover": "再発見",
        "title.rotation": "ヘビーローテーション",
        "note.rediscover": "以前よく聴いていたのに、しばらく聴いていない曲",
        "note.rotation": "この30日間でよく聴いた曲",
        "by.once": "Nightshift が作成しました。",
        "by.weekly": "Nightshift が毎週更新します。",
        "by.monthly": "Nightshift が毎月更新します。",
    },
    "pl": {
        "fam.Classical & Film": "Klasyka i film",
        "fam.Other": "Inne",
        "language": "Polish",
        "title.genre": "Top {genre} dla Ciebie",
        "title.monthly": "Twój miks miesiąca",
        "title.weekly": "Twoje odkrycia tygodnia",
        "title.rediscover": "Odkryte na nowo",
        "title.rotation": "Na okrągło",
        "note.rediscover": "Utwory, których kiedyś często słuchałeś, a od dawna nie słyszałeś",
        "note.rotation": "Twoje najczęściej słuchane utwory z ostatnich 30 dni",
        "by.once": "Przygotowane przez Nightshift.",
        "by.weekly": "Nightshift odświeża ją co tydzień.",
        "by.monthly": "Nightshift odświeża ją co miesiąc.",
    },
    "ru": {
        "fam.Classical & Film": "Классика и кино",
        "fam.Other": "Другое",
        "language": "Russian",
        "title.genre": "Лучшее в жанре {genre} для тебя",
        "title.monthly": "Твой микс месяца",
        "title.weekly": "Твои открытия недели",
        "title.rediscover": "Заново открытое",
        "title.rotation": "На повторе",
        "note.rediscover": "Песни, которые ты раньше часто слушал, но давно не включал",
        "note.rotation": "Твои самые прослушиваемые песни за последние 30 дней",
        "by.once": "Собрано Nightshift.",
        "by.weekly": "Nightshift обновляет каждую неделю.",
        "by.monthly": "Nightshift обновляет каждый месяц.",
    },
}


def lang_of(code: str | None) -> str:
    code = (code or "").lower()[:2]
    return code if code in TEXT else "en"


def family(lang: str | None, name: str) -> str:
    """A genre family's name for display; most are the same in every language."""
    return TEXT[lang_of(lang)].get("fam." + name) or name


def t(lang: str | None, key: str, **kw) -> str:
    text = TEXT[lang_of(lang)].get(key) or TEXT["en"][key]
    return text.format(**kw) if kw else text
