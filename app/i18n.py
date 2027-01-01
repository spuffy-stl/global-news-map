"""Visitor-language UI + lazy headline translation (SMA-829).

Everything here is inert unless config.TRANSLATION_ENABLED is set (default
OFF): with the flag off, detect_lang() always answers "en", localize() is a
no-op and no provider is ever called, so the site renders exactly as before.

Privacy (analytics stance, SMA-816): the visitor's language is derived per
request from the gnm_lang preference cookie (set only by the manual
switcher), Accept-Language, or Cloudflare's CF-IPCountry header. Nothing
about the visitor — IP, country, language — is stored or logged; the
database holds only per-headline translations, per-outlet languages and a
monthly character counter.

Lazy translation: a headline is translated only when a visitor asks for a
language it is not yet cached in. Translations are keyed by a hash of the
original title (db.headline_translations), so each headline is translated at
most once per language, ever. SMA-862: the cache outlives the headline (crawl
pruning never deletes a translation; eviction is age-only, see
db.TRANSLATION_CACHE_TTL_DAYS), and a second key — the normalized story URL —
lets a lightly retitled story reuse its translation (rule:
is_material_retitle). A title already detected as the reader's language while
translating it into another language skips the provider too. Each outlet's
detected language is memoised
(db.source_languages); once an outlet is confidently known to publish in the
reader's language its headlines are never sent to the provider. SMA-950:
outlets with a `lang:` in sources.yaml start out confidently known
(seed_source_languages), so even their first same-language reader is free.
A monthly character ceiling (TRANSLATION_MONTHLY_CHAR_BUDGET) caps spend — once reached,
uncached headlines are served in the original language until the month
rolls over.
"""
import calendar
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

import requests

from . import config, db
from .textclean import normalize_title, normalize_url

log = logging.getLogger("global-news-map.i18n")

DEFAULT_LANG = "en"
COOKIE_NAME = "gnm_lang"

# Native names, in switcher order.
LANGUAGES = {
    "en": "English",
    "es": "Español",
    "fr": "Français",
    "de": "Deutsch",
    "pt": "Português",
    "it": "Italiano",
    "ar": "العربية",
    "ru": "Русский",
    "zh": "中文",
    "ja": "日本語",
    "ko": "한국어",
    "hi": "हिन्दी",
    "tr": "Türkçe",
}
RTL = {"ar"}

# Visitor country (ISO-3166 alpha-2, from CF-IPCountry) -> UI language. Only
# consulted when Accept-Language names no supported language.
COUNTRY_LANG = {
    **dict.fromkeys(
        "ES MX AR CO CL PE VE EC GT CU BO DO HN PY SV NI CR PA UY PR GQ".split(), "es"),
    **dict.fromkeys("FR BE LU MC SN CI ML BF NE TG BJ GN CD CG GA CM MG HT".split(), "fr"),
    **dict.fromkeys("DE AT LI".split(), "de"),
    **dict.fromkeys("PT BR AO MZ CV GW ST TL".split(), "pt"),
    **dict.fromkeys("IT SM VA".split(), "it"),
    **dict.fromkeys(
        "SA AE EG IQ JO KW LB LY MA OM QA SY TN YE DZ BH SD PS MR".split(), "ar"),
    **dict.fromkeys("RU BY KZ KG".split(), "ru"),
    **dict.fromkeys("CN TW HK MO".split(), "zh"),
    "JP": "ja",
    **dict.fromkeys("KR KP".split(), "ko"),
    "IN": "hi",
    "TR": "tr",
}

# --- UI chrome strings -------------------------------------------------------
# English is the source of truth and the fallback for any missing key. The
# client (app.js t()) carries the same English literals as fallbacks, so a
# page without window.GNM_I18N renders exactly as before.

STRINGS = {
    "en": {
        "search_ph": "🔍 Search {n} countries and stories… ( / )",
        "loading": "loading…",
        "zoom_tip": "Tip: scroll or pinch to zoom — regions appear, then country-level stories.",
        "top_stories": "Top stories",
        "top_now": "Top stories right now",
        "trending_countries": "🔥 Trending countries",
        "share": "↗ Share",
        "copied": "✓ Copied",
        "summary_toggle": "Show summary",  # SMA-1050 expander; SMA-1076: names the action
        "select_hint": "Select a region on the map to see its top headlines.",
        "read_full": "Read the full story",
        "read_full_at": "Read the full story at {source}",
        "loading_headlines": "Loading headlines…",
        "load_failed": "Could not load headlines. Please try again.",
        "no_headlines": "No headlines yet — the next crawl (every 6 hours) will pick this up.",
        "world_hint": "Fresh from local outlets worldwide — click a continent or region on the map to drill into local coverage.",
        "list_end_prompt": "Pick a country on the map to see its local headlines.",
        "list_end_cta": "See local headlines from {country}",
        "stories": "{n} stories",
        "newest": "newest {t}",
        "sources": "Sources:",
        "updated": "Updated {t} · {n} stories",
        "no_stories": "No stories yet",
        "original": "Original",
        "language": "Language",
        "lang_auto": "Auto",
        "just_now": "just now",
        "m_ago": "{n}m ago",
        "h_ago": "{n}h ago",
        "d_ago": "{n}d ago",
        "cont.north-america": "North America",
        "cont.south-america": "Latin America",
        "cont.europe": "Europe",
        "cont.africa": "Africa",
        "cont.middle-east": "Middle East",
        "cont.asia-pacific": "Asia-Pacific",
        # SMA-1092: ?lang= country-page <title>/meta/OG templates. Static
        # strings (no provider call); {country} is i18n.country_name().
        # meta.country_desc_one is the n == 1 form (same text where the
        # language needs no singular).
        "meta.country_title": "{country} News — Today's Headlines on the News Map",
        "meta.country_desc": "Today's top headlines from {n} local news outlets in {country}, updated every 6 hours by the Global News Map.",
        "meta.country_desc_one": "Today's top headlines from {n} local news outlet in {country}, updated every 6 hours by the Global News Map.",
    },
    "es": {
        "search_ph": "🔍 Buscar en {n} países y noticias… ( / )",
        "loading": "cargando…",
        "zoom_tip": "Consejo: desplázate o pellizca para hacer zoom — aparecen las regiones y luego las noticias de cada país.",
        "top_stories": "Noticias principales",
        "top_now": "Noticias principales ahora",
        "share": "↗ Compartir",
        "copied": "✓ Copiado",
        "summary_toggle": "Resumen",  # SMA-1050: country-card summary expander
        "select_hint": "Selecciona una región en el mapa para ver sus titulares principales.",
        "read_full": "Leer la noticia completa",
        "read_full_at": "Leer la noticia completa en {source}",
        "loading_headlines": "Cargando titulares…",
        "load_failed": "No se pudieron cargar los titulares. Inténtalo de nuevo.",
        "no_headlines": "Aún no hay titulares — la próxima actualización (cada 6 horas) los traerá.",
        "world_hint": "Recién llegado de medios locales de todo el mundo — haz clic en un continente o región del mapa para ver la cobertura local.",
        "list_end_prompt": "Elige un país en el mapa para ver sus titulares locales.",
        "list_end_cta": "Ver titulares locales de {country}",
        "stories": "{n} noticias",
        "newest": "la más reciente {t}",
        "sources": "Fuentes:",
        "updated": "Actualizado {t} · {n} noticias",
        "no_stories": "Aún no hay noticias",
        "original": "Original",
        "language": "Idioma",
        "lang_auto": "Automático",
        "just_now": "ahora mismo",
        "m_ago": "hace {n} min",
        "h_ago": "hace {n} h",
        "d_ago": "hace {n} d",
        "cont.north-america": "América del Norte",
        "cont.south-america": "América Latina",
        "cont.europe": "Europa",
        "cont.africa": "África",
        "cont.middle-east": "Oriente Medio",
        "cont.asia-pacific": "Asia-Pacífico",
        "meta.country_title": "{country}: noticias y titulares de hoy en el mapa de noticias",
        "meta.country_desc": "{country}: los titulares más importantes de hoy de {n} medios locales, actualizados cada 6 horas por Global News Map.",
        "meta.country_desc_one": "{country}: los titulares más importantes de hoy de {n} medio local, actualizados cada 6 horas por Global News Map.",
    },
    "fr": {
        "search_ph": "🔍 Rechercher parmi {n} pays et articles… ( / )",
        "loading": "chargement…",
        "zoom_tip": "Astuce : faites défiler ou pincez pour zoomer — les régions apparaissent, puis l’actualité de chaque pays.",
        "top_stories": "À la une",
        "top_now": "À la une en ce moment",
        "share": "↗ Partager",
        "copied": "✓ Copié",
        "summary_toggle": "Résumé",  # SMA-1050: country-card summary expander
        "select_hint": "Sélectionnez une région sur la carte pour voir ses principaux titres.",
        "read_full": "Lire l’article complet",
        "read_full_at": "Lire l’article complet sur {source}",
        "loading_headlines": "Chargement des titres…",
        "load_failed": "Impossible de charger les titres. Veuillez réessayer.",
        "no_headlines": "Pas encore de titres — la prochaine collecte (toutes les 6 heures) s’en chargera.",
        "world_hint": "Tout frais des médias locaux du monde entier — cliquez sur un continent ou une région de la carte pour explorer la couverture locale.",
        "list_end_prompt": "Choisissez un pays sur la carte pour voir ses titres locaux.",
        "list_end_cta": "Voir les titres locaux : {country}",
        "stories": "{n} articles",
        "newest": "le plus récent {t}",
        "sources": "Sources :",
        "updated": "Mis à jour {t} · {n} articles",
        "no_stories": "Pas encore d’articles",
        "original": "Original",
        "language": "Langue",
        "lang_auto": "Automatique",
        "just_now": "à l’instant",
        "m_ago": "il y a {n} min",
        "h_ago": "il y a {n} h",
        "d_ago": "il y a {n} j",
        "cont.north-america": "Amérique du Nord",
        "cont.south-america": "Amérique latine",
        "cont.europe": "Europe",
        "cont.africa": "Afrique",
        "cont.middle-east": "Moyen-Orient",
        "cont.asia-pacific": "Asie-Pacifique",
        "meta.country_title": "Actualités {country} — les gros titres du jour sur la carte de l’info",
        "meta.country_desc": "{country} : les principaux titres du jour de {n} médias locaux, mis à jour toutes les 6 heures par Global News Map.",
        "meta.country_desc_one": "{country} : les principaux titres du jour de {n} média local, mis à jour toutes les 6 heures par Global News Map.",
    },
    "de": {
        "search_ph": "🔍 {n} Länder und Artikel durchsuchen… ( / )",
        "loading": "wird geladen…",
        "zoom_tip": "Tipp: scrollen oder zoomen — erst erscheinen Regionen, dann Meldungen pro Land.",
        "top_stories": "Top-Meldungen",
        "top_now": "Top-Meldungen gerade jetzt",
        "share": "↗ Teilen",
        "copied": "✓ Kopiert",
        "summary_toggle": "Zusammenfassung",  # SMA-1050: country-card summary expander
        "select_hint": "Wähle eine Region auf der Karte, um ihre Top-Schlagzeilen zu sehen.",
        "read_full": "Ganzen Artikel lesen",
        "read_full_at": "Ganzen Artikel bei {source} lesen",
        "loading_headlines": "Schlagzeilen werden geladen…",
        "load_failed": "Schlagzeilen konnten nicht geladen werden. Bitte erneut versuchen.",
        "no_headlines": "Noch keine Schlagzeilen — der nächste Abruf (alle 6 Stunden) holt sie.",
        "world_hint": "Frisch von lokalen Medien weltweit — klicke auf einen Kontinent oder eine Region, um die lokale Berichterstattung zu sehen.",
        "list_end_prompt": "Wähle ein Land auf der Karte, um seine lokalen Schlagzeilen zu sehen.",
        "list_end_cta": "Lokale Schlagzeilen aus {country}",
        "stories": "{n} Meldungen",
        "newest": "neueste {t}",
        "sources": "Quellen:",
        "updated": "Aktualisiert {t} · {n} Meldungen",
        "no_stories": "Noch keine Meldungen",
        "original": "Original",
        "language": "Sprache",
        "lang_auto": "Automatisch",
        "just_now": "gerade eben",
        "m_ago": "vor {n} Min.",
        "h_ago": "vor {n} Std.",
        "d_ago": "vor {n} T.",
        "cont.north-america": "Nordamerika",
        "cont.south-america": "Lateinamerika",
        "cont.europe": "Europa",
        "cont.africa": "Afrika",
        "cont.middle-east": "Naher Osten",
        "cont.asia-pacific": "Asien-Pazifik",
        "meta.country_title": "{country}: Nachrichten und Schlagzeilen von heute auf der News-Karte",
        "meta.country_desc": "{country}: die wichtigsten Schlagzeilen von heute aus {n} lokalen Nachrichtenquellen, alle 6 Stunden aktualisiert von Global News Map.",
        "meta.country_desc_one": "{country}: die wichtigsten Schlagzeilen von heute aus {n} lokalen Nachrichtenquelle, alle 6 Stunden aktualisiert von Global News Map.",
    },
    "pt": {
        "search_ph": "🔍 Pesquisar {n} países e notícias… ( / )",
        "loading": "carregando…",
        "zoom_tip": "Dica: role ou faça pinça para ampliar — aparecem as regiões e depois as notícias de cada país.",
        "top_stories": "Principais notícias",
        "top_now": "Principais notícias agora",
        "share": "↗ Compartilhar",
        "copied": "✓ Copiado",
        "summary_toggle": "Resumo",  # SMA-1050: country-card summary expander
        "select_hint": "Selecione uma região no mapa para ver as principais manchetes.",
        "read_full": "Ler a notícia completa",
        "read_full_at": "Ler a notícia completa em {source}",
        "loading_headlines": "Carregando manchetes…",
        "load_failed": "Não foi possível carregar as manchetes. Tente novamente.",
        "no_headlines": "Ainda sem manchetes — a próxima coleta (a cada 6 horas) vai trazê-las.",
        "world_hint": "Direto de veículos locais do mundo todo — clique em um continente ou região do mapa para ver a cobertura local.",
        "list_end_prompt": "Escolha um país no mapa para ver suas manchetes locais.",
        "list_end_cta": "Ver manchetes locais de {country}",
        "stories": "{n} notícias",
        "newest": "mais recente {t}",
        "sources": "Fontes:",
        "updated": "Atualizado {t} · {n} notícias",
        "no_stories": "Ainda sem notícias",
        "original": "Original",
        "language": "Idioma",
        "lang_auto": "Automático",
        "just_now": "agora mesmo",
        "m_ago": "há {n} min",
        "h_ago": "há {n} h",
        "d_ago": "há {n} d",
        "cont.north-america": "América do Norte",
        "cont.south-america": "América Latina",
        "cont.europe": "Europa",
        "cont.africa": "África",
        "cont.middle-east": "Oriente Médio",
        "cont.asia-pacific": "Ásia-Pacífico",
        "meta.country_title": "{country}: notícias e manchetes de hoje no mapa de notícias",
        "meta.country_desc": "{country}: as principais manchetes de hoje de {n} veículos de imprensa locais, atualizadas a cada 6 horas pelo Global News Map.",
        "meta.country_desc_one": "{country}: as principais manchetes de hoje de {n} veículo de imprensa local, atualizadas a cada 6 horas pelo Global News Map.",
    },
    "it": {
        "search_ph": "🔍 Cerca tra {n} paesi e notizie… ( / )",
        "loading": "caricamento…",
        "zoom_tip": "Suggerimento: scorri o pizzica per ingrandire — compaiono le regioni, poi le notizie di ogni paese.",
        "top_stories": "Notizie principali",
        "top_now": "Notizie principali adesso",
        "share": "↗ Condividi",
        "copied": "✓ Copiato",
        "summary_toggle": "Riepilogo",  # SMA-1050: country-card summary expander
        "select_hint": "Seleziona una regione sulla mappa per vederne i titoli principali.",
        "read_full": "Leggi l’articolo completo",
        "read_full_at": "Leggi l’articolo completo su {source}",
        "loading_headlines": "Caricamento dei titoli…",
        "load_failed": "Impossibile caricare i titoli. Riprova.",
        "no_headlines": "Ancora nessun titolo — il prossimo aggiornamento (ogni 6 ore) li porterà.",
        "world_hint": "Appena arrivati dai media locali di tutto il mondo — fai clic su un continente o una regione della mappa per la copertura locale.",
        "list_end_prompt": "Scegli un paese sulla mappa per vedere i suoi titoli locali.",
        "list_end_cta": "Vedi i titoli locali: {country}",
        "stories": "{n} notizie",
        "newest": "più recente {t}",
        "sources": "Fonti:",
        "updated": "Aggiornato {t} · {n} notizie",
        "no_stories": "Ancora nessuna notizia",
        "original": "Originale",
        "language": "Lingua",
        "lang_auto": "Automatica",
        "just_now": "adesso",
        "m_ago": "{n} min fa",
        "h_ago": "{n} h fa",
        "d_ago": "{n} g fa",
        "cont.north-america": "Nord America",
        "cont.south-america": "America Latina",
        "cont.europe": "Europa",
        "cont.africa": "Africa",
        "cont.middle-east": "Medio Oriente",
        "cont.asia-pacific": "Asia-Pacifico",
        "meta.country_title": "{country}: notizie e titoli di oggi sulla mappa delle notizie",
        "meta.country_desc": "{country}: i principali titoli di oggi da {n} testate locali, aggiornati ogni 6 ore da Global News Map.",
        "meta.country_desc_one": "{country}: i principali titoli di oggi da {n} testata locale, aggiornati ogni 6 ore da Global News Map.",
    },
    "ar": {
        "search_ph": "🔍 ابحث في الأخبار و{n} دولة… ( / )",
        "loading": "جارٍ التحميل…",
        "zoom_tip": "نصيحة: مرّر أو اقرص للتكبير — تظهر المناطق ثم أخبار كل دولة.",
        "top_stories": "أهم الأخبار",
        "top_now": "أهم الأخبار الآن",
        "share": "↗ مشاركة",
        "copied": "✓ تم النسخ",
        "summary_toggle": "ملخص",  # SMA-1050: country-card summary expander
        "select_hint": "اختر منطقة على الخريطة لعرض أهم عناوينها.",
        "read_full": "اقرأ الخبر كاملًا",
        "read_full_at": "اقرأ الخبر كاملًا على {source}",
        "loading_headlines": "جارٍ تحميل العناوين…",
        "load_failed": "تعذّر تحميل العناوين. يُرجى المحاولة مرة أخرى.",
        "no_headlines": "لا توجد عناوين بعد — سيجلبها التحديث القادم (كل 6 ساعات).",
        "world_hint": "أحدث ما نشرته وسائل الإعلام المحلية حول العالم — انقر على قارة أو منطقة في الخريطة لاستكشاف التغطية المحلية.",
        "list_end_prompt": "اختر دولة على الخريطة لترى عناوينها المحلية.",
        "list_end_cta": "شاهد العناوين المحلية من {country}",
        "stories": "{n} خبر",
        "newest": "الأحدث {t}",
        "sources": "المصادر:",
        "updated": "حُدّث {t} · {n} خبر",
        "no_stories": "لا توجد أخبار بعد",
        "original": "الأصل",
        "language": "اللغة",
        "lang_auto": "تلقائي",
        "just_now": "الآن",
        "m_ago": "منذ {n} د",
        "h_ago": "منذ {n} س",
        "d_ago": "منذ {n} يوم",
        "cont.north-america": "أمريكا الشمالية",
        "cont.south-america": "أمريكا اللاتينية",
        "cont.europe": "أوروبا",
        "cont.africa": "أفريقيا",
        "cont.middle-east": "الشرق الأوسط",
        "cont.asia-pacific": "آسيا والمحيط الهادئ",
        "meta.country_title": "أخبار {country} — عناوين اليوم على خريطة الأخبار",
        "meta.country_desc": "{country}: أبرز عناوين اليوم من وسائل الإعلام المحلية ({n})، تُحدَّث كل 6 ساعات على Global News Map.",
        "meta.country_desc_one": "{country}: أبرز عناوين اليوم من وسائل الإعلام المحلية ({n})، تُحدَّث كل 6 ساعات على Global News Map.",  # no singular form
    },
    "ru": {
        "search_ph": "🔍 Поиск по {n} странам и новостям… ( / )",
        "loading": "загрузка…",
        "zoom_tip": "Совет: прокрутите или сведите пальцы для масштаба — появятся регионы, затем новости стран.",
        "top_stories": "Главные новости",
        "top_now": "Главные новости сейчас",
        "share": "↗ Поделиться",
        "copied": "✓ Скопировано",
        "summary_toggle": "Кратко",  # SMA-1050: country-card summary expander
        "select_hint": "Выберите регион на карте, чтобы увидеть главные заголовки.",
        "read_full": "Читать полностью",
        "read_full_at": "Читать полностью на {source}",
        "loading_headlines": "Загрузка заголовков…",
        "load_failed": "Не удалось загрузить заголовки. Попробуйте ещё раз.",
        "no_headlines": "Заголовков пока нет — следующий сбор (каждые 6 часов) их добавит.",
        "world_hint": "Свежее от местных СМИ со всего мира — нажмите на континент или регион на карте, чтобы увидеть местные новости.",
        "list_end_prompt": "Выберите страну на карте, чтобы увидеть её местные новости.",
        "list_end_cta": "Местные новости: {country}",
        "stories": "Новостей: {n}",
        "newest": "последняя {t}",
        "sources": "Источники:",
        "updated": "Обновлено {t} · новостей: {n}",
        "no_stories": "Новостей пока нет",
        "original": "Оригинал",
        "language": "Язык",
        "lang_auto": "Автоматически",
        "just_now": "только что",
        "m_ago": "{n} мин назад",
        "h_ago": "{n} ч назад",
        "d_ago": "{n} д назад",
        "cont.north-america": "Северная Америка",
        "cont.south-america": "Латинская Америка",
        "cont.europe": "Европа",
        "cont.africa": "Африка",
        "cont.middle-east": "Ближний Восток",
        "cont.asia-pacific": "Азиатско-Тихоокеанский регион",
        "meta.country_title": "{country}: новости и главные заголовки дня на карте новостей",
        "meta.country_desc": "{country}: главные заголовки дня из местных СМИ ({n}), обновляются каждые 6 часов на Global News Map.",
        "meta.country_desc_one": "{country}: главные заголовки дня из местных СМИ ({n}), обновляются каждые 6 часов на Global News Map.",  # no singular form
    },
    "zh": {
        "search_ph": "🔍 搜索 {n} 个国家和新闻… ( / )",
        "loading": "加载中…",
        "zoom_tip": "提示：滚动或双指缩放 — 先显示地区，再显示各国新闻。",
        "top_stories": "热门新闻",
        "top_now": "此刻热门新闻",
        "share": "↗ 分享",
        "copied": "✓ 已复制",
        "summary_toggle": "摘要",  # SMA-1050: country-card summary expander
        "select_hint": "在地图上选择一个地区，查看其热门头条。",
        "read_full": "阅读全文",
        "read_full_at": "在 {source} 阅读全文",
        "loading_headlines": "正在加载头条…",
        "load_failed": "无法加载头条，请重试。",
        "no_headlines": "暂无头条 — 下一次抓取（每 6 小时）会更新。",
        "world_hint": "来自全球本地媒体的最新消息 — 点击地图上的大洲或地区，深入了解本地报道。",
        "list_end_prompt": "在地图上选择一个国家，查看其本地头条。",
        "list_end_cta": "查看{country}的本地头条",
        "stories": "{n} 条新闻",
        "newest": "最新 {t}",
        "sources": "来源：",
        "updated": "更新于 {t} · {n} 条新闻",
        "no_stories": "暂无新闻",
        "original": "原文",
        "language": "语言",
        "lang_auto": "自动",
        "just_now": "刚刚",
        "m_ago": "{n} 分钟前",
        "h_ago": "{n} 小时前",
        "d_ago": "{n} 天前",
        "cont.north-america": "北美洲",
        "cont.south-america": "拉丁美洲",
        "cont.europe": "欧洲",
        "cont.africa": "非洲",
        "cont.middle-east": "中东",
        "cont.asia-pacific": "亚太地区",
        "meta.country_title": "{country}新闻 — 新闻地图上的今日头条",
        "meta.country_desc": "{country}今日要闻：来自{n}家当地新闻媒体的头条，由 Global News Map 每 6 小时更新。",
        "meta.country_desc_one": "{country}今日要闻：来自{n}家当地新闻媒体的头条，由 Global News Map 每 6 小时更新。",  # no singular form
    },
    "ja": {
        "search_ph": "🔍 {n}か国とニュースを検索… ( / )",
        "loading": "読み込み中…",
        "zoom_tip": "ヒント：スクロールまたはピンチで拡大 — 地域、続いて国別のニュースが表示されます。",
        "top_stories": "トップニュース",
        "top_now": "今のトップニュース",
        "share": "↗ 共有",
        "copied": "✓ コピーしました",
        "summary_toggle": "要約",  # SMA-1050: country-card summary expander
        "select_hint": "地図上の地域を選ぶと、その地域のトップ見出しが表示されます。",
        "read_full": "記事全文を読む",
        "read_full_at": "{source} で記事全文を読む",
        "loading_headlines": "見出しを読み込み中…",
        "load_failed": "見出しを読み込めませんでした。もう一度お試しください。",
        "no_headlines": "まだ見出しはありません — 次回の取得（6時間ごと）で反映されます。",
        "world_hint": "世界中の地元メディアから届いた最新ニュース — 地図上の大陸や地域をクリックして地元の報道を見てみましょう。",
        "list_end_prompt": "地図で国を選ぶと、その国の地元ニュースが見られます。",
        "list_end_cta": "{country}の地元ニュースを見る",
        "stories": "{n}件のニュース",
        "newest": "最新 {t}",
        "sources": "情報源：",
        "updated": "{t}に更新 · {n}件のニュース",
        "no_stories": "まだニュースはありません",
        "original": "原文",
        "language": "言語",
        "lang_auto": "自動",
        "just_now": "たった今",
        "m_ago": "{n}分前",
        "h_ago": "{n}時間前",
        "d_ago": "{n}日前",
        "cont.north-america": "北米",
        "cont.south-america": "ラテンアメリカ",
        "cont.europe": "ヨーロッパ",
        "cont.africa": "アフリカ",
        "cont.middle-east": "中東",
        "cont.asia-pacific": "アジア太平洋",
        "meta.country_title": "{country}のニュース — ニュースマップで見る今日のヘッドライン",
        "meta.country_desc": "{country}の今日の主要ニュース。現地メディア{n}社の見出しを Global News Map が6時間ごとに更新します。",
        "meta.country_desc_one": "{country}の今日の主要ニュース。現地メディア{n}社の見出しを Global News Map が6時間ごとに更新します。",  # no singular form
    },
    "ko": {
        "search_ph": "🔍 {n}개국과 뉴스 검색… ( / )",
        "loading": "불러오는 중…",
        "zoom_tip": "팁: 스크롤하거나 손가락으로 확대하세요 — 지역이 먼저 나타나고, 이어서 국가별 뉴스가 표시됩니다.",
        "top_stories": "주요 뉴스",
        "top_now": "지금 주요 뉴스",
        "trending_countries": "🔥 화제의 국가",
        "share": "↗ 공유",
        "copied": "✓ 복사됨",
        "summary_toggle": "요약",  # SMA-1050: country-card summary expander
        "select_hint": "지도에서 지역을 선택하면 주요 헤드라인을 볼 수 있습니다.",
        "read_full": "기사 전문 보기",
        "read_full_at": "{source}에서 기사 전문 보기",
        "loading_headlines": "헤드라인을 불러오는 중…",
        "load_failed": "헤드라인을 불러오지 못했습니다. 다시 시도해 주세요.",
        "no_headlines": "아직 헤드라인이 없습니다 — 다음 수집(6시간마다) 때 반영됩니다.",
        "world_hint": "전 세계 현지 언론의 최신 소식 — 지도에서 대륙이나 지역을 클릭해 현지 보도를 살펴보세요.",
        "list_end_prompt": "지도에서 국가를 선택하면 현지 헤드라인을 볼 수 있습니다.",
        "list_end_cta": "{country} 현지 헤드라인 보기",
        "stories": "뉴스 {n}건",
        "newest": "최신 {t}",
        "sources": "출처:",
        "updated": "{t} 업데이트 · 뉴스 {n}건",
        "no_stories": "아직 뉴스가 없습니다",
        "original": "원문",
        "language": "언어",
        "lang_auto": "자동",
        "just_now": "방금",
        "m_ago": "{n}분 전",
        "h_ago": "{n}시간 전",
        "d_ago": "{n}일 전",
        "cont.north-america": "북미",
        "cont.south-america": "중남미",
        "cont.europe": "유럽",
        "cont.africa": "아프리카",
        "cont.middle-east": "중동",
        "cont.asia-pacific": "아시아·태평양",
        "meta.country_title": "{country} 뉴스 — 뉴스 지도로 보는 오늘의 헤드라인",
        "meta.country_desc": "{country}의 오늘 주요 헤드라인 — 현지 언론사 {n}곳의 기사를 Global News Map이 6시간마다 업데이트합니다.",
        "meta.country_desc_one": "{country}의 오늘 주요 헤드라인 — 현지 언론사 {n}곳의 기사를 Global News Map이 6시간마다 업데이트합니다.",  # no singular form
    },
    "hi": {
        "search_ph": "🔍 {n} देशों और ख़बरों में खोजें… ( / )",
        "loading": "लोड हो रहा है…",
        "zoom_tip": "सुझाव: ज़ूम करने के लिए स्क्रॉल या पिंच करें — पहले क्षेत्र, फिर देश-स्तर की ख़बरें दिखेंगी।",
        "top_stories": "मुख्य ख़बरें",
        "top_now": "अभी की मुख्य ख़बरें",
        "share": "↗ साझा करें",
        "copied": "✓ कॉपी हो गया",
        "summary_toggle": "सारांश",  # SMA-1050: country-card summary expander
        "select_hint": "मुख्य सुर्खियाँ देखने के लिए मानचित्र पर कोई क्षेत्र चुनें।",
        "read_full": "पूरी ख़बर पढ़ें",
        "read_full_at": "{source} पर पूरी ख़बर पढ़ें",
        "loading_headlines": "सुर्खियाँ लोड हो रही हैं…",
        "load_failed": "सुर्खियाँ लोड नहीं हो सकीं। कृपया फिर से कोशिश करें।",
        "no_headlines": "अभी कोई सुर्खी नहीं — अगला अपडेट (हर 6 घंटे) इन्हें ले आएगा।",
        "world_hint": "दुनिया भर के स्थानीय माध्यमों से ताज़ा — स्थानीय कवरेज देखने के लिए मानचित्र पर किसी महाद्वीप या क्षेत्र पर क्लिक करें।",
        "list_end_prompt": "स्थानीय सुर्ख़ियाँ देखने के लिए मानचित्र पर कोई देश चुनें।",
        "list_end_cta": "{country} की स्थानीय सुर्ख़ियाँ देखें",
        "stories": "{n} ख़बरें",
        "newest": "नवीनतम {t}",
        "sources": "स्रोत:",
        "updated": "{t} अपडेट हुआ · {n} ख़बरें",
        "no_stories": "अभी कोई ख़बर नहीं",
        "original": "मूल",
        "language": "भाषा",
        "lang_auto": "स्वचालित",
        "just_now": "अभी",
        "m_ago": "{n} मिनट पहले",
        "h_ago": "{n} घंटे पहले",
        "d_ago": "{n} दिन पहले",
        "cont.north-america": "उत्तरी अमेरिका",
        "cont.south-america": "लैटिन अमेरिका",
        "cont.europe": "यूरोप",
        "cont.africa": "अफ़्रीका",
        "cont.middle-east": "मध्य पूर्व",
        "cont.asia-pacific": "एशिया-प्रशांत",
        "meta.country_title": "{country} समाचार — न्यूज़ मैप पर आज की सुर्खियाँ",
        "meta.country_desc": "{country} की आज की प्रमुख सुर्खियाँ, {n} स्थानीय समाचार स्रोतों से — Global News Map हर 6 घंटे में अपडेट करता है।",
        "meta.country_desc_one": "{country} की आज की प्रमुख सुर्खियाँ, {n} स्थानीय समाचार स्रोत से — Global News Map हर 6 घंटे में अपडेट करता है।",
    },
    "tr": {
        "search_ph": "🔍 {n} ülkede ve haberlerde ara… ( / )",
        "loading": "yükleniyor…",
        "zoom_tip": "İpucu: yakınlaştırmak için kaydırın veya iki parmakla açın — önce bölgeler, sonra ülke haberleri görünür.",
        "top_stories": "Öne çıkan haberler",
        "top_now": "Şu anda öne çıkan haberler",
        "share": "↗ Paylaş",
        "copied": "✓ Kopyalandı",
        "summary_toggle": "Özet",  # SMA-1050: country-card summary expander
        "select_hint": "Öne çıkan manşetleri görmek için haritada bir bölge seçin.",
        "read_full": "Haberin tamamını oku",
        "read_full_at": "Haberin tamamını {source} sitesinde oku",
        "loading_headlines": "Manşetler yükleniyor…",
        "load_failed": "Manşetler yüklenemedi. Lütfen tekrar deneyin.",
        "no_headlines": "Henüz manşet yok — bir sonraki tarama (6 saatte bir) bunları getirecek.",
        "world_hint": "Dünyanın dört bir yanındaki yerel yayınlardan taze haberler — yerel habercilik için haritada bir kıtaya veya bölgeye tıklayın.",
        "list_end_prompt": "Yerel manşetlerini görmek için haritadan bir ülke seçin.",
        "list_end_cta": "{country} yerel manşetlerini gör",
        "stories": "{n} haber",
        "newest": "en yeni {t}",
        "sources": "Kaynaklar:",
        "updated": "{t} güncellendi · {n} haber",
        "no_stories": "Henüz haber yok",
        "original": "Orijinal",
        "language": "Dil",
        "lang_auto": "Otomatik",
        "just_now": "az önce",
        "m_ago": "{n} dk önce",
        "h_ago": "{n} sa önce",
        "d_ago": "{n} gün önce",
        "cont.north-america": "Kuzey Amerika",
        "cont.south-america": "Latin Amerika",
        "cont.europe": "Avrupa",
        "cont.africa": "Afrika",
        "cont.middle-east": "Orta Doğu",
        "cont.asia-pacific": "Asya-Pasifik",
        "meta.country_title": "{country} Haberleri — Haber Haritasında Bugünün Manşetleri",
        "meta.country_desc": "{country} için bugünün öne çıkan manşetleri: {n} yerel haber kaynağından, Global News Map tarafından her 6 saatte bir güncellenir.",
        "meta.country_desc_one": "{country} için bugünün öne çıkan manşetleri: {n} yerel haber kaynağından, Global News Map tarafından her 6 saatte bir güncellenir.",  # no singular form
    },
}


# --- Country answer block (SMA-1109) ------------------------------------------
# Server-only templates for the country page's <h1> and answer block
# (question heading + extractive lead). Same facts as the SMA-1048 English
# lead in every language; English reproduces it exactly. Templates carry
# whole clauses so each language keeps its own word order. {where} is
# answer.where filled with the country name and region — English uses the
# taxonomy region, other languages the localized continent (cont.*), so the
# lead never mixes languages. *_one keys are the n == 1 forms.
ANSWER_STRINGS = {
    "en": {
        "answer.h1": "{country} News — Today's Headlines",
        "answer.heading": "What’s happening in {country} today?",
        "answer.where": "{country} ({region})",
        "answer.stories": "{n} fresh stories",
        "answer.stories_one": "{n} fresh story",
        "answer.outlets": "{n} tracked local news outlets",
        "answer.outlets_one": "{n} tracked local news outlet",
        "answer.from_some": "from {p} of its {n} tracked local news outlets",
        "answer.from_all": "from its {outlets}",
        "answer.from_any": "from local news outlets",
        "answer.lead": "As of {date}, the Global News Map has {stories} for {where} {from}.",
        "answer.latest": " The latest headline is “{title}” from {source}.",
        "answer.latest_nosrc": " The latest headline is “{title}”.",
        "answer.empty": "As of {date}, there are no fresh headlines for {where} on the Global News Map — its {outlets} have not published recently. The page updates every 6 hours.",
    },
    "es": {
        "answer.h1": "{country}: noticias y titulares de hoy",
        "answer.heading": "{country}: ¿qué está pasando hoy?",
        "answer.where": "{country} ({region})",
        "answer.stories": "{n} noticias recientes",
        "answer.stories_one": "{n} noticia reciente",
        "answer.outlets": "{n} medios locales seguidos",
        "answer.outlets_one": "{n} medio local seguido",
        "answer.from_some": "de {p} de sus {n} medios locales seguidos",
        "answer.from_all": "de {outlets}",
        "answer.from_any": "de medios locales",
        "answer.lead": "{where}: a {date}, Global News Map reúne {stories} {from}.",
        "answer.latest": " El titular más reciente es «{title}», de {source}.",
        "answer.latest_nosrc": " El titular más reciente es «{title}».",
        "answer.empty": "{where}: a {date}, Global News Map no tiene titulares recientes de {outlets}. La página se actualiza cada 6 horas.",
    },
    "fr": {
        "answer.h1": "Actualités {country} : les gros titres du jour",
        "answer.heading": "{country} : que se passe-t-il aujourd’hui ?",
        "answer.where": "{country} ({region})",
        "answer.stories": "{n} articles récents",
        "answer.stories_one": "{n} article récent",
        "answer.outlets": "{n} médias locaux suivis",
        "answer.outlets_one": "{n} média local suivi",
        "answer.from_some": "provenant de {p} des {n} médias locaux suivis",
        "answer.from_all": "provenant de {outlets}",
        "answer.from_any": "provenant de médias locaux",
        "answer.lead": "{where} : au {date}, Global News Map recense {stories} {from}.",
        "answer.latest": " Le titre le plus récent : « {title} » ({source}).",
        "answer.latest_nosrc": " Le titre le plus récent : « {title} ».",
        "answer.empty": "{where} : au {date}, Global News Map n’affiche aucun titre récent provenant de {outlets}. La page est mise à jour toutes les 6 heures.",
    },
    "de": {
        "answer.h1": "{country}: Nachrichten und Schlagzeilen von heute",
        "answer.heading": "{country}: Was passiert heute?",
        "answer.where": "{country} ({region})",
        "answer.stories": "{n} aktuelle Meldungen",
        "answer.stories_one": "{n} aktuelle Meldung",
        # Dative: always follows "aus".
        "answer.outlets": "{n} beobachteten lokalen Nachrichtenquellen",
        "answer.outlets_one": "{n} beobachteten lokalen Nachrichtenquelle",
        "answer.from_some": "aus {p} von {n} beobachteten lokalen Nachrichtenquellen",
        "answer.from_all": "aus {outlets}",
        "answer.from_any": "aus lokalen Nachrichtenquellen",
        "answer.lead": "{where}: Stand {date} zeigt Global News Map {stories} {from}.",
        "answer.latest": " Die neueste Schlagzeile: „{title}“ ({source}).",
        "answer.latest_nosrc": " Die neueste Schlagzeile: „{title}“.",
        "answer.empty": "{where}: Stand {date} zeigt Global News Map keine aktuellen Schlagzeilen aus {outlets}. Die Seite wird alle 6 Stunden aktualisiert.",
    },
    "pt": {
        "answer.h1": "{country}: notícias e manchetes de hoje",
        "answer.heading": "{country}: o que está acontecendo hoje?",
        "answer.where": "{country} ({region})",
        "answer.stories": "{n} notícias recentes",
        "answer.stories_one": "{n} notícia recente",
        "answer.outlets": "{n} veículos de imprensa locais acompanhados",
        "answer.outlets_one": "{n} veículo de imprensa local acompanhado",
        "answer.from_some": "de {p} dos {n} veículos de imprensa locais acompanhados",
        "answer.from_all": "de {outlets}",
        "answer.from_any": "de veículos de imprensa locais",
        "answer.lead": "{where}: em {date}, o Global News Map reúne {stories} {from}.",
        "answer.latest": " A manchete mais recente é “{title}”, de {source}.",
        "answer.latest_nosrc": " A manchete mais recente é “{title}”.",
        "answer.empty": "{where}: em {date}, o Global News Map não tem manchetes recentes de {outlets}. A página é atualizada a cada 6 horas.",
    },
    "it": {
        "answer.h1": "{country}: notizie e titoli di oggi",
        "answer.heading": "{country}: cosa succede oggi?",
        "answer.where": "{country} ({region})",
        "answer.stories": "{n} notizie recenti",
        "answer.stories_one": "{n} notizia recente",
        "answer.outlets": "{n} testate locali monitorate",
        "answer.outlets_one": "{n} testata locale monitorata",
        "answer.from_some": "da {p} delle {n} testate locali monitorate",
        "answer.from_all": "da {outlets}",
        "answer.from_any": "da testate locali",
        "answer.lead": "{where}: al {date}, Global News Map raccoglie {stories} {from}.",
        "answer.latest": " Il titolo più recente è «{title}» di {source}.",
        "answer.latest_nosrc": " Il titolo più recente è «{title}».",
        "answer.empty": "{where}: al {date}, Global News Map non ha titoli recenti da {outlets}. La pagina si aggiorna ogni 6 ore.",
    },
    "ar": {
        # Counts in parentheses (as in meta.country_desc) sidestep Arabic
        # number agreement.
        "answer.h1": "أخبار {country}: عناوين اليوم",
        "answer.heading": "ماذا يحدث في {country} اليوم؟",
        "answer.where": "{country} ({region})",
        "answer.stories": "أخبار حديثة ({n})",
        "answer.outlets": "وسائل الإعلام المحلية المتابَعة ({n})",
        "answer.from_some": "من {p} من أصل {n} من وسائل الإعلام المحلية المتابَعة",
        "answer.from_all": "من {outlets}",
        "answer.from_any": "من وسائل الإعلام المحلية",
        "answer.lead": "{where}: حتى {date}، يعرض Global News Map {stories} {from}.",
        "answer.latest": " أحدث عنوان هو «{title}» من {source}.",
        "answer.latest_nosrc": " أحدث عنوان هو «{title}».",
        "answer.empty": "{where}: حتى {date}، لا توجد على Global News Map عناوين حديثة من {outlets}. تُحدَّث الصفحة كل 6 ساعات.",
    },
    "ru": {
        # Counts in parentheses sidestep Russian plural forms; СМИ is
        # indeclinable, so the genitive after «из» reads naturally.
        "answer.h1": "{country}: новости и главные заголовки дня",
        "answer.heading": "{country}: что происходит сегодня?",
        "answer.where": "{country} ({region})",
        "answer.stories": "свежие материалы ({n})",
        "answer.outlets": "отслеживаемых местных СМИ ({n})",
        "answer.from_some": "из {p} из {n} отслеживаемых местных СМИ",
        "answer.from_all": "из {outlets}",
        "answer.from_any": "из местных СМИ",
        "answer.lead": "{where}: на {date} Global News Map показывает {stories} {from}.",
        "answer.latest": " Последний заголовок — «{title}» ({source}).",
        "answer.latest_nosrc": " Последний заголовок — «{title}».",
        "answer.empty": "{where}: на {date} на Global News Map нет свежих заголовков из {outlets}. Страница обновляется каждые 6 часов.",
    },
    "zh": {
        "answer.h1": "{country}新闻：今日头条",
        "answer.heading": "{country}今天发生了什么？",
        "answer.where": "{country}（{region}）",
        "answer.stories": "{n}条最新新闻",
        "answer.outlets": "{n}家追踪的当地新闻媒体",
        "answer.from_some": "来自其追踪的{n}家当地新闻媒体中的{p}家",
        "answer.from_all": "来自{outlets}",
        "answer.from_any": "来自当地新闻媒体",
        "answer.lead": "截至{date}，Global News Map 收录了{where}{from}的{stories}。",
        "answer.latest": "最新头条是{source}的“{title}”。",
        "answer.latest_nosrc": "最新头条是“{title}”。",
        "answer.empty": "截至{date}，Global News Map 上暂无{where}的最新头条——{outlets}近期没有发布新内容。本页每 6 小时更新一次。",
    },
    "ja": {
        "answer.h1": "{country}のニュース：今日のヘッドライン",
        "answer.heading": "{country}では今日何が起きているのか？",
        "answer.where": "{country}（{region}）",
        "answer.stories": "最新ニュース{n}件",
        "answer.outlets": "追跡中の現地メディア{n}社",
        "answer.from_some": "追跡中の現地メディア{n}社のうち{p}社から",
        "answer.from_all": "{outlets}から",
        "answer.from_any": "現地メディアから",
        "answer.lead": "{date}現在、Global News Map には{where}の{stories}が{from}届いています。",
        "answer.latest": "最新の見出しは{source}の「{title}」です。",
        "answer.latest_nosrc": "最新の見出しは「{title}」です。",
        "answer.empty": "{date}現在、Global News Map には{where}の最新ニュースがありません。{outlets}は最近記事を公開していません。このページは6時間ごとに更新されます。",
    },
    "ko": {
        "answer.h1": "{country} 뉴스: 오늘의 헤드라인",
        "answer.heading": "오늘 {country}에서는 무슨 일이 일어나고 있을까요?",
        "answer.where": "{country}({region})",
        "answer.stories": "최신 기사 {n}건",
        "answer.stories_one": "최신 기사 {n}건",  # no singular form
        "answer.outlets": "추적 중인 현지 언론사 {n}곳",
        "answer.outlets_one": "추적 중인 현지 언론사 {n}곳",  # no singular form
        "answer.from_some": "추적 중인 현지 언론사 {n}곳 중 {p}곳에서",
        "answer.from_all": "{outlets}에서",
        "answer.from_any": "현지 언론사에서",
        "answer.lead": "{date} 기준 Global News Map에는 {from} 수집한 {where} {stories}이 있습니다.",
        "answer.latest": " 가장 최근 헤드라인은 {source}의 “{title}”입니다.",
        "answer.latest_nosrc": " 가장 최근 헤드라인은 “{title}”입니다.",
        "answer.empty": "{date} 기준 Global News Map에는 {where}의 최신 헤드라인이 없습니다. {outlets}이 최근 기사를 게시하지 않았습니다. 이 페이지는 6시간마다 업데이트됩니다.",
    },
    "hi": {
        "answer.h1": "{country} समाचार: आज की सुर्खियाँ",
        "answer.heading": "आज {country} में क्या हो रहा है?",
        "answer.where": "{country} ({region})",
        "answer.stories": "{n} ताज़ा ख़बरें",
        "answer.stories_one": "{n} ताज़ा ख़बर",
        # Oblique case: always followed by "से".
        "answer.outlets": "{n} ट्रैक किए गए स्थानीय समाचार स्रोतों",
        "answer.outlets_one": "{n} ट्रैक किए गए स्थानीय समाचार स्रोत",
        "answer.from_some": "अपने {n} ट्रैक किए गए स्थानीय समाचार स्रोतों में से {p} से",
        "answer.from_all": "{outlets} से",
        "answer.from_any": "स्थानीय समाचार स्रोतों से",
        "answer.lead": "{date} तक, Global News Map पर {where} के लिए {from} {stories} हैं।",
        "answer.lead_one": "{date} तक, Global News Map पर {where} के लिए {from} {stories} है।",
        "answer.latest": " सबसे ताज़ा सुर्ख़ी {source} की “{title}” है।",
        "answer.latest_nosrc": " सबसे ताज़ा सुर्ख़ी “{title}” है।",
        "answer.empty": "{date} तक, Global News Map पर {where} की कोई ताज़ा सुर्ख़ी नहीं है — {outlets} से हाल में कुछ प्रकाशित नहीं हुआ। यह पेज हर 6 घंटे में अपडेट होता है।",
    },
    "tr": {
        # Turkish takes no plural after a number; ablative is in the template.
        "answer.h1": "{country} Haberleri: Bugünün Manşetleri",
        "answer.heading": "{country} gündemi: bugün neler oluyor?",
        "answer.where": "{country} ({region})",
        "answer.stories": "{n} güncel haber",
        "answer.outlets": "takip edilen {n} yerel haber kaynağı",
        "answer.from_some": "takip edilen {n} yerel haber kaynağının {p} tanesinden",
        "answer.from_all": "takip edilen {n} yerel haber kaynağından",
        "answer.from_any": "yerel haber kaynaklarından",
        "answer.lead": "{where}: {date} itibarıyla Global News Map'te {from} gelen {stories} bulunuyor.",
        "answer.latest": " En son manşet {source} kaynağından: “{title}”.",
        "answer.latest_nosrc": " En son manşet: “{title}”.",
        "answer.empty": "{where}: {date} itibarıyla Global News Map'te güncel manşet yok; {outlets} son zamanlarda haber yayımlamadı. Sayfa her 6 saatte bir güncellenir.",
    },
}
for _code, _table in ANSWER_STRINGS.items():
    STRINGS[_code].update(_table)

# Long-form dates for the answer lead (SMA-1109). English keeps the SMA-1048
# "January 1, 2027"; month names are static (no locale dependency).
_MONTHS = {
    "es": "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre",
    "fr": "janvier février mars avril mai juin juillet août septembre octobre novembre décembre",
    "de": "Januar Februar März April Mai Juni Juli August September Oktober November Dezember",
    "pt": "janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro",
    "it": "gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre",
    "ar": "يناير فبراير مارس أبريل مايو يونيو يوليو أغسطس سبتمبر أكتوبر نوفمبر ديسمبر",
    "ru": "января февраля марта апреля мая июня июля августа сентября октября ноября декабря",
    "hi": "जनवरी फ़रवरी मार्च अप्रैल मई जून जुलाई अगस्त सितंबर अक्टूबर नवंबर दिसंबर",
    "tr": "Ocak Şubat Mart Nisan Mayıs Haziran Temmuz Ağustos Eylül Ekim Kasım Aralık",
}
_MONTHS = {code: names.split() for code, names in _MONTHS.items()}


def format_date(lang, dt):
    """dt as a long-form date in lang (e.g. fr '1er janvier 2027')."""
    d, m, y = dt.day, dt.month, dt.year
    if lang in ("zh", "ja"):
        return f"{y}年{m}月{d}日"
    if lang == "ko":
        return f"{y}년 {m}월 {d}일"
    if lang not in _MONTHS:
        return dt.strftime("%B %-d, %Y")
    month = _MONTHS[lang][m - 1]
    if lang == "fr" and d == 1:
        return f"1er {month} {y}"
    if lang == "it" and d == 1:
        return f"1º {month} {y}"
    if lang in ("es", "pt"):
        return f"{d} de {month} de {y}"
    if lang == "de":
        return f"{d}. {month} {y}"
    if lang == "ru":
        return f"{d} {month} {y} г."
    return f"{d} {month} {y}"


def t_n(lang, key, n, **kw):
    """t() choosing key + '_one' when n == 1 and lang defines that form."""
    if n == 1 and key + "_one" in STRINGS.get(lang, {}):
        key += "_one"
    return t(lang, key, n=n, **kw)


_SERVER_ONLY = ("meta.", "answer.")


def strings(lang):
    """The full UI string table for lang, English-filled for missing keys.
    Server-only templates (meta.* head tags, SMA-1092; answer.* country
    answer block, SMA-1109) stay out of it — the client never renders them."""
    out = dict(STRINGS[DEFAULT_LANG])
    out.update(STRINGS.get(lang, {}))
    return {k: v for k, v in out.items() if not k.startswith(_SERVER_ONLY)}


# --- Country names + head tags (SMA-1092) -------------------------------------
# CLDR display names per non-English language, generated by
# scripts/make_country_names.py (static data; never a provider call).
with open(os.path.join(config.APP_DIR, "country_names.json"), encoding="utf-8") as _f:
    COUNTRY_NAMES = json.load(_f)


def country_name(lang, admin, default):
    """admin's display name in lang; default (the taxonomy label) for
    English or a country the table lacks."""
    return COUNTRY_NAMES.get(lang, {}).get(admin) or default


def country_meta(lang, admin, label, n_sources):
    """(title, description) for a country page in lang. English reproduces
    the SMA-550 strings exactly."""
    name = country_name(lang, admin, label)
    key = "meta.country_desc_one" if n_sources == 1 else "meta.country_desc"
    return (t(lang, "meta.country_title", country=name),
            t(lang, key, country=name, n=n_sources))


def t(lang, key, **kw):
    s = STRINGS.get(lang, {}).get(key) or STRINGS[DEFAULT_LANG][key]
    # Single pass, so a value containing "{...}" (a headline, SMA-1109) is
    # never itself substituted.
    return _PLACEHOLDER_RE.sub(
        lambda m: str(kw[m.group(1)]) if m.group(1) in kw else m.group(0), s)


_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")


# --- Language detection ------------------------------------------------------

def normalize(code):
    """'pt-BR' / 'zh-Hans' / 'EN' -> supported base code, or None."""
    if not code:
        return None
    base = code.strip().lower().replace("_", "-").split("-")[0]
    return base if base in LANGUAGES else None


def _from_accept_language(header):
    """First supported language in Accept-Language, honouring q-values."""
    prefs = []
    for i, part in enumerate((header or "").split(",")):
        bits = part.strip().split(";")
        if not bits[0]:
            continue
        q = 1.0
        for b in bits[1:]:
            b = b.strip()
            if b.startswith("q="):
                try:
                    q = float(b[2:])
                except ValueError:
                    q = 0.0
        prefs.append((-q, i, bits[0]))
    for neg_q, _, tag in sorted(prefs):
        if neg_q < 0:
            lang = normalize(tag)
            if lang:
                return lang
    return None


def detect_lang(headers, cookies):
    """Visitor language for this request. Order: the manual switcher's
    preference cookie, Accept-Language, then the Cloudflare IP-country
    header. Always DEFAULT_LANG when translation is off. Nothing is stored."""
    if not config.TRANSLATION_ENABLED:
        return DEFAULT_LANG
    return (
        normalize(cookies.get(COOKIE_NAME))
        or _from_accept_language(headers.get("accept-language"))
        or COUNTRY_LANG.get((headers.get("cf-ipcountry") or "").upper())
        or DEFAULT_LANG
    )


def is_active(lang):
    """True when headlines should be localized for lang on this request."""
    return config.TRANSLATION_ENABLED and lang in LANGUAGES


# --- Providers ---------------------------------------------------------------
# Each provider takes (texts, target_lang) and returns [(translated,
# detected_source_lang)] in input order, or raises on failure.

_TIMEOUT = 4  # seconds — a slow provider must not stall page renders
_http = requests.Session()

# Provider-specific target codes where they differ from ours.
_AZURE_CODES = {"zh": "zh-Hans"}
_GOOGLE_CODES = {"zh": "zh-CN"}


def _azure(texts, lang):
    if not config.AZURE_TRANSLATOR_KEY:
        raise RuntimeError("AZURE_TRANSLATOR_KEY not set")
    headers = {"Ocp-Apim-Subscription-Key": config.AZURE_TRANSLATOR_KEY,
               "Content-Type": "application/json"}
    if config.AZURE_TRANSLATOR_REGION:
        headers["Ocp-Apim-Subscription-Region"] = config.AZURE_TRANSLATOR_REGION
    r = _http.post(
        "https://api.cognitive.microsofttranslator.com/translate",
        params={"api-version": "3.0", "to": _AZURE_CODES.get(lang, lang),
                "textType": "plain"},
        headers=headers,
        json=[{"Text": s} for s in texts],
        timeout=_TIMEOUT,
    )
    r.raise_for_status()
    return [
        (row["translations"][0]["text"],
         normalize((row.get("detectedLanguage") or {}).get("language")))
        for row in r.json()
    ]


def _google(texts, lang):
    if not config.GOOGLE_TRANSLATE_API_KEY:
        raise RuntimeError("GOOGLE_TRANSLATE_API_KEY not set")
    r = _http.post(
        "https://translation.googleapis.com/language/translate/v2",
        params={"key": config.GOOGLE_TRANSLATE_API_KEY},
        json={"q": texts, "target": _GOOGLE_CODES.get(lang, lang), "format": "text"},
        timeout=_TIMEOUT,
    )
    r.raise_for_status()
    return [
        (row["translatedText"], normalize(row.get("detectedSourceLanguage")))
        for row in r.json()["data"]["translations"]
    ]


def _dev(texts, lang):
    """Offline stub for local testing: never touches the network or spends.
    'Detects' plain-ASCII titles as English; everything else is 'und'."""
    out = []
    for s in texts:
        src = "en" if s.isascii() else "und"
        out.append((s if src == lang else "[%s] %s" % (lang, s), src))
    return out


PROVIDERS = {"azure": _azure, "google": _google, "dev": _dev}

# Azure caps a request at 1000 elements / 50k chars; stay well inside both.
_BATCH = 100
# After a provider failure, serve originals for a while instead of
# re-trying (and stalling) on every request.
_BACKOFF_S = 300
_backoff_until = 0.0
# Serialises provider calls so concurrent requests for the same page don't
# pay to translate the same headlines twice.
_translate_lock = threading.Lock()


def _month():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _day():
    # Same translation_usage table: "YYYY-MM-DD" rows never collide with
    # the "YYYY-MM" monthly rows /api/status reads.
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# --- Who is asking (SMA-926) ---------------------------------------------------
# December's budget went 90% in 2 days to first-time translation of fresh
# headlines for traffic GA never sees: a steady ~25-30 /country/ hits an
# hour sweeping all 115 countries in rotation. Search-engine indexers still
# get translated pages (indexed content unchanged, but paced — see
# _spend_left); every other bot, and requests with no User-Agent, are
# served cached translations only and never reach the provider.
_INDEXER_RE = re.compile(
    r"(googlebot|google-inspectiontool|bingbot|applebot|duckduckbot)", re.I)
_BOT_RE = re.compile(
    r"(bot|crawl|spider|slurp|scrap|preview|headless|phantomjs|lighthouse|"
    r"python|curl|wget|httpx|aiohttp|go-http|java/|okhttp|libwww|"
    r"node-fetch|axios|monitor|checker|http-client)", re.I)


def client_class(user_agent):
    """(kind, token): kind is "indexer", "bot" or "human"; token names the
    matched crawler (for the spend log line), "" for humans."""
    ua = (user_agent or "").strip()
    if not ua:
        return ("bot", "no-ua")
    m = _INDEXER_RE.search(ua)
    if m:
        return ("indexer", m.group(1).lower())
    m = _BOT_RE.search(ua)
    if m:
        return ("bot", m.group(1).lower())
    return ("human", "")


def _day_kind(kind):
    # SMA-973: per-client-kind day rows ("YYYY-MM-DD:indexer") in the same
    # table, so who spent today's allowance survives a container restart
    # (the spend log line does not).
    return "%s:%s" % (_day(), kind)


def _pacing():
    """(month_used, day_used, allowance): today's allowance is the budget
    left at the start of the day split evenly over the days left in the
    month. allowance is None with pacing off."""
    month_used = db.get_translation_usage(_month())["chars"]
    day_used = db.get_translation_usage(_day())["chars"]
    if not config.TRANSLATION_DAILY_PACING:
        return month_used, day_used, None
    now = datetime.now(timezone.utc)
    days_left = calendar.monthrange(now.year, now.month)[1] - now.day + 1
    allowance = (config.TRANSLATION_MONTHLY_CHAR_BUDGET
                 - (month_used - day_used)) // days_left
    return month_used, day_used, max(0, allowance)


def _spend_left(kind, pacing=None):
    """Characters this request may still send to the provider: the
    monthly ceiling, and with pacing on, today's share of what was left
    at the start of the day (an indexer gets only part of that share)."""
    month_used, day_used, allowance = pacing or _pacing()
    left = config.TRANSLATION_MONTHLY_CHAR_BUDGET - month_used
    if allowance is not None:
        if kind == "indexer":
            allowance = int(allowance * config.TRANSLATION_INDEXER_DAILY_SHARE)
        left = min(left, allowance - day_used)
    return max(0, left)


def usage():
    """Current-month character usage vs the ceiling (for /api/status),
    plus today's paced allowance (SMA-973): day_used / day_allowance /
    day_left, and spend_left for a human and for an indexer request."""
    u = db.get_translation_usage(_month())
    u["budget"] = config.TRANSLATION_MONTHLY_CHAR_BUDGET
    u["provider"] = config.TRANSLATION_PROVIDER
    pacing = _pacing()
    _, day_used, allowance = pacing
    u["day"] = _day()
    u["day_used"] = day_used
    u["day_allowance"] = allowance
    u["day_left"] = None if allowance is None else max(0, allowance - day_used)
    u["spend_left"] = _spend_left("human", pacing)
    u["indexer_spend_left"] = _spend_left("indexer", pacing)
    u["day_by_client"] = {k: db.get_translation_usage(_day_kind(k))["chars"]
                          for k in ("indexer", "human")}
    return u


def _call_provider(texts, lang, kind="human"):
    global _backoff_until
    fn = PROVIDERS.get(config.TRANSLATION_PROVIDER)
    if fn is None:
        log.error("unknown TRANSLATION_PROVIDER %r", config.TRANSLATION_PROVIDER)
        return None
    if time.monotonic() < _backoff_until:
        return None
    out = []
    try:
        for i in range(0, len(texts), _BATCH):
            chunk = texts[i:i + _BATCH]
            out.extend(fn(chunk, lang))
            # Counted for the dev stub too, so the ceiling is testable offline.
            db.add_translation_usage(_month(), sum(len(s) for s in chunk))
            db.add_translation_usage(_day(), sum(len(s) for s in chunk))
            db.add_translation_usage(_day_kind(kind), sum(len(s) for s in chunk))
    except Exception as e:
        # Log the failure class only — never the request (keys live in it).
        log.warning("translation provider %s failed: %s",
                    config.TRANSLATION_PROVIDER, type(e).__name__)
        _backoff_until = time.monotonic() + _BACKOFF_S
        return out or None
    return out


def _translate_missing(pending, lang, client=("human", "")):
    """pending: {title_hash: (title, source, story_url, title_norm)} not yet
    cached for lang. Translates what the budget allows, caches it, memoises
    outlet languages. Returns {title_hash: (translated, source_lang)}.
    client is client_class() of the request (paces indexers, logs spend)."""
    with _translate_lock:
        # Another request may have filled these while we waited.
        cached = db.get_translations(pending.keys(), lang)
        todo = [(h, *v) for h, v in pending.items() if h not in cached]
        if not todo:
            return cached
        # Spend ceiling: translate only what still fits this month / today.
        left = _spend_left(client[0])
        fit = []
        for row in todo:
            if len(row[1]) > left:
                break
            left -= len(row[1])
            fit.append(row)
        if len(fit) < len(todo):
            log.info("translation budget reached; %d headlines served untranslated",
                     len(todo) - len(fit))
        todo = fit
        if not todo:
            return cached
        # SMA-926: which traffic spends (client kind + crawler token only,
        # never the raw User-Agent or anything identifying the visitor).
        log.info("translating %d headlines (%d chars) lang=%s client=%s%s",
                 len(todo), sum(len(row[1]) for row in todo), lang,
                 client[0], ":" + client[1] if client[1] else "")
        results = _call_provider([row[1] for row in todo], lang, client[0])
        if not results:
            return cached
        rows, detections = [], []
        for (h, title, src, url, norm), (translated, detected) in zip(todo, results):
            if detected == lang:
                translated = title  # already in the reader's language
            rows.append((h, translated, detected, url, norm))
            cached[h] = (translated, detected)
            if detected:
                detections.append((src, detected))
        db.put_translations(rows, lang)
        db.record_source_languages(detections)
        return cached


# An outlet must be detected in the same language this many times in a row
# before its headlines skip the provider for readers of that language.
SOURCE_CONFIDENCE = 3


def seed_source_languages():
    """SMA-950: load the `lang:` declared per source in sources.yaml into
    db.source_languages at SOURCE_CONFIDENCE, so localize() skips the
    provider for same-language readers from the first request instead of
    after SOURCE_CONFIDENCE paid detections. Run at startup; idempotent.
    Unseeded outlets keep learning at runtime, and a disagreeing runtime
    detection still resets a seed (db.record_source_languages).

    No source-language hint is passed to the provider: with one set, Google
    and Azure stop returning the detected language, which is both how a
    same-language title is recognised and how a wrong seed gets corrected."""
    seeds = {s: l for s, l in config.SOURCE_LANGS.items() if l in LANGUAGES}
    skipped = sorted(set(config.SOURCE_LANGS) - set(seeds))
    if skipped:
        log.warning("ignoring unsupported outlet lang for %s", ", ".join(skipped))
    n = db.seed_source_languages(seeds, SOURCE_CONFIDENCE)
    log.info("seeded %d outlet languages (%d declared)", n, len(seeds))
    return n

# SMA-862 retitle rule. A story (same normalized URL) whose title changed
# reuses its cached translation only when the edit is cosmetic:
#   - same title after normalize_title (case, punctuation, whitespace), or
#   - an edge-only edit: the shorter title appears intact and contiguous in
#     the longer one (a "LIVE:" / "UPDATE" prefix, a "- Outlet" suffix),
#     covering at least RETITLE_MIN_SHARED of the longer title's words,
#     and no number changed.
# Anything else is material and re-translated: any mid-title word change
# (e.g. "will" -> "will not"), any changed number (casualty counts, scores,
# dates), or a larger added/removed clause. The original title is always
# shown under its translation, so a reused translation never hides the
# current wording.
RETITLE_MIN_SHARED = 0.6
_DIGIT_RE = re.compile(r"\d")


def is_material_retitle(old_norm, new_norm):
    """True when new_norm differs from old_norm (both normalize_title keys)
    enough to need a fresh translation. See the rule above."""
    if old_norm == new_norm:
        return False
    a, b = old_norm.split(), new_norm.split()
    if not a or not b:
        return True
    nums = lambda ws: sorted(w for w in ws if _DIGIT_RE.search(w))
    if nums(a) != nums(b):
        return True
    short, longer = (a, b) if len(a) <= len(b) else (b, a)
    n = len(short)
    if not any(longer[i:i + n] == short for i in range(len(longer) - n + 1)):
        return True
    return n / len(longer) < RETITLE_MIN_SHARED


def _story_key(it):
    url = it.get("url")
    return normalize_url(url) if url else None


def localize(items, lang, user_agent=None):
    """Return items with title_translated / title_lang added where a
    translation into lang exists or can be made. `title` always stays the
    original. A no-op (same list back) when translation is off.
    user_agent: the request's User-Agent. Non-indexing bots get cached
    translations only (SMA-926); None means a trusted caller (human)."""
    if not items or not is_active(lang):
        return items
    try:
        hashes = [db.title_hash(it.get("title") or "") for it in items]
        cached = db.get_translations(hashes, lang)
        misses = [(h, it) for h, it in zip(hashes, items)
                  if h not in cached and (it.get("title") or "").strip()]
        if misses:
            # Second key: same story URL, cosmetically retitled.
            by_url = db.get_translations_by_url(
                (_story_key(it) for _, it in misses), lang)
            known = db.get_known_source_langs(h for h, _ in misses)
            already, still = [], []
            for h, it in misses:
                norm = normalize_title(it["title"])
                for old_norm, translated, src_lang in by_url.get(_story_key(it), ()):
                    if not is_material_retitle(old_norm, norm):
                        # A same-language original must show the new title.
                        cached[h] = ((it["title"], src_lang) if src_lang == lang
                                     else (translated, src_lang))
                        break
                else:
                    if known.get(h) == lang:
                        # Detected as lang while translating it elsewhere:
                        # nothing to translate. Cache it (zero chars spent).
                        cached[h] = (it["title"], lang)
                        already.append((h, it["title"], lang, _story_key(it), norm))
                    else:
                        still.append((h, it, norm))
            db.put_translations(already, lang)
            langs = db.get_source_languages(it.get("source") for _, it, _ in still)
            pending = {}
            for h, it, norm in still:
                src_lang, agree = langs.get(it.get("source"), (None, 0))
                if src_lang == lang and agree >= SOURCE_CONFIDENCE:
                    continue  # memoised: this outlet already writes in lang
                pending[h] = (it["title"], it.get("source"), _story_key(it), norm)
            client = (("human", "") if user_agent is None
                      else client_class(user_agent))
            if pending and client[0] != "bot":
                cached.update(_translate_missing(pending, lang, client))
    except Exception:
        log.exception("headline localization failed; serving originals")
        return items
    out = []
    for h, it in zip(hashes, items):
        hit = cached.get(h)
        if hit and hit[0] and hit[0] != it.get("title"):
            it = dict(it, title_translated=hit[0], title_lang=hit[1] or "")
        out.append(it)
    return out
