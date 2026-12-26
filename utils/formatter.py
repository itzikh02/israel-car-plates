"""Builds Telegram HTML messages and inline keyboards from getData() results.

Rules:
- Every dynamic value is passed through html.escape().
- Optional fields are shown only when they hold a real value (no "לא ידוע" noise).
- Core identity fields (manufacturer/model/year) keep a "לא ידוע" fallback so the
  message layout stays stable.
"""

import datetime
import html

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

BOT_SIGNATURE = "\nהופק על ידי @israelcarplatesbot"
STOLEN_CAR_URL = "https://www.gov.il/apps/police/stolencar"
MAX_MESSAGE_LEN = 4000  # Telegram hard limit is 4096

UNKNOWN = "לא ידוע"


# ---------------------------------------------------------------------------
# Value helpers
# ---------------------------------------------------------------------------
def clean(val):
    """Return a stripped string, or None for empty / zero / placeholder values."""
    if val is None:
        return None
    s = str(val).strip()
    if s in ("", "0", "0.0", "None", "null") or s.startswith("לא ידוע"):
        return None
    return s


def esc(val):
    return html.escape(str(val), quote=False)


def num(val):
    """Format a positive number with thousands separators, else None."""
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if f <= 0:
        return None
    return f"{int(f):,}" if f == int(f) else f"{f:,.1f}"


def is_on(val):
    try:
        return int(val) == 1
    except (TypeError, ValueError):
        return False


def fmt_date(val):
    """'2027-03-06' / '2027-03-06 00:00:00' / 20270306 -> '06/03/2027'."""
    s = clean(val)
    if not s:
        return None
    s = s.split(" ")[0].split("T")[0].split(".")[0]
    try:
        if "-" in s:
            d = datetime.date.fromisoformat(s)
        elif len(s) == 8 and s.isdigit():
            d = datetime.date(int(s[:4]), int(s[4:6]), int(s[6:]))
        else:
            return s
        return d.strftime("%d/%m/%Y")
    except ValueError:
        return s


def fmt_year_month(val):
    """'2023-3' / 202305 / 2017 -> '03/2023' / '05/2023' / '2017'."""
    s = clean(val)
    if not s:
        return None
    s = s.split(".")[0]
    if "-" in s:
        y, _, m = s.partition("-")
        return f"{int(m):02d}/{y}" if m.isdigit() and y.isdigit() else s
    if len(s) == 6 and s.isdigit():
        return f"{s[4:]}/{s[:4]}"
    return s


def parse_date(val):
    s = clean(val)
    if not s:
        return None
    try:
        return datetime.date.fromisoformat(s.split(" ")[0])
    except ValueError:
        return None


def line(emoji, label, value, code=False):
    """A '<emoji> <b>label:</b> value' line, or '' when value is empty."""
    if value is None or value == "":
        return ""
    v = f"<code>{esc(value)}</code>" if code else esc(value)
    return f"{emoji} <b>{esc(label)}:</b> {v}\n"


def raw_line(emoji, label, value_html):
    """Same as line() but value is pre-escaped HTML."""
    if not value_html:
        return ""
    return f"{emoji} <b>{esc(label)}:</b> {value_html}\n"


def _truncate(text):
    if len(text) <= MAX_MESSAGE_LEN:
        return text
    return text[: MAX_MESSAGE_LEN - 20].rsplit("\n", 1)[0] + "\n…"


# ---------------------------------------------------------------------------
# Derived values
# ---------------------------------------------------------------------------
def test_validity(tokef_dt, today=None):
    """Return pre-escaped HTML describing test (license) validity, or None."""
    d = parse_date(tokef_dt)
    if not d:
        return None
    today = today or datetime.date.today()
    days = (d - today).days
    date_s = f"<code>{d.strftime('%d/%m/%Y')}</code>"
    if days < 0:
        return f"{date_s} ⛔️ <b>פג תוקף</b> (לפני {-days:,} ימים)"
    if days <= 60:
        return f"{date_s} ⚠️ נותרו {days} ימים"
    return date_s


def disabled_text(data):
    if data.get("is_disabled") != 1:
        return "לא"
    rec = data.get("disabled") or {}
    sug = rec.get("SUG TAV")
    try:
        sug = int(sug) if sug is not None else None
    except (TypeError, ValueError):
        pass
    # SUG TAV: 1 = regular, 2 = wheelchair (inferred; not officially documented)
    sug_label = {1: "רגיל", 2: "כיסא גלגלים"}.get(sug, str(sug) if sug is not None else None)
    extras = []
    if sug_label:
        extras.append(f"סוג: {esc(sug_label)}")
    tag_date = fmt_date(rec.get("TAARICH HAFAKAT TAG"))
    if tag_date:
        extras.append(f"הופק: <code>{esc(tag_date)}</code>")
    return f"כן ({', '.join(extras)})" if extras else "כן"


def model_display(basic):
    kinuy = clean(basic.get("kinuy_mishari"))
    degem = clean(basic.get("degem_nm"))
    if kinuy and degem and kinuy != degem:
        return f"{kinuy} / {degem}"
    return kinuy or degem or UNKNOWN


def propulsion(model):
    tech = clean(model.get("technologiat_hanaa_nm"))
    return None if tech in (None, "הנעה רגילה") else tech


def gearbox(model):
    v = model.get("automatic_ind")
    if v is None:
        return None
    return "אוטומטית" if is_on(v) else "ידנית"


def history_changes(history):
    """List of positive modification indicators from the history registry."""
    flags = [
        ("gapam_ind", "הותקן גפ\"מ"),
        ("shnui_zeva_ind", "שינוי צבע"),
        ("shinui_mivne_ind", "שינוי מבנה"),
        ("shinui_zmig_ind", "שינוי מידת צמיגים"),
    ]
    return [label for key, label in flags if is_on((history or {}).get(key))]


def hands_text(owners):
    if not owners or not owners.get("hands"):
        return None
    hands = owners["hands"]
    current = owners["timeline"][-1]["type"] if owners.get("timeline") else None
    s = f"יד {hands}"
    if current:
        s += f" (נוכחית: {current})"
    return s


SAFETY_SYSTEMS = [
    ("abs_ind", "ABS"),
    ("bakarat_yatzivut_ind", "בקרת יציבות"),
    ("maarechet_ezer_labalam_ind", "מערכת עזר לבלימה"),
    ("bakarat_stiya_menativ_ind", "בקרת סטייה מנתיב"),
    ("bakarat_stiya_activ_s", "בקרת סטייה אקטיבית"),
    ("nitur_merhak_milfanim_ind", "ניטור מרחק מלפנים"),
    ("bakarat_shyut_adaptivit_ind", "בקרת שיוט אדפטיבית"),
    ("zihuy_holchey_regel_ind", "זיהוי הולכי רגל"),
    ("blimat_hirum_lifnei_holhei_regel_ofanaim", "בלימת חירום להולכי רגל ואופניים"),
    ("zihuy_rechev_do_galgali", "זיהוי רכב דו-גלגלי"),
    ("zihuy_beshetah_nistar_ind", "זיהוי בשטח מת"),
    ("hitnagshut_cad_shetah_met", "התרעת התנגשות צד"),
    ("zihuy_matzav_hitkarvut_mesukenet_ind", "זיהוי התקרבות מסוכנת"),
    ("blima_otomatit_nesia_leahor", "בלימה אוטומטית ברוורס"),
    ("matzlemat_reverse_ind", "מצלמת רוורס"),
    ("hayshaney_lahatz_avir_batzmigim_ind", "חיישני לחץ אוויר בצמיגים"),
    ("hayshaney_hagorot_ind", "חיישני חגורות"),
    ("zihuy_tamrurey_tnua_ind", "זיהוי תמרורים"),
    ("bakarat_mehirut_isa", "בקרת מהירות חכמה"),
    ("teura_automatit_benesiya_kadima_ind", "תאורה אוטומטית"),
    ("shlita_automatit_beorot_gvohim_ind", "אורות גבוהים אוטומטיים"),
    ("alco_lock", "אלקו-לוק"),
]

COMFORT = [
    ("mazgan_ind", "מזגן"),
    ("hege_koah_ind", "הגה כוח"),
    ("halon_bagg_ind", "חלון בגג"),
    ("galgaley_sagsoget_kala_ind", "חישוקי סגסוגת"),
]


# ---------------------------------------------------------------------------
# Main message
# ---------------------------------------------------------------------------
def _header(data, vehicle_type):
    status = data.get("status")
    basic = data.get("basic") or {}
    parts = []
    if status == "dead":
        bitul = fmt_date(basic.get("bitul_dt"))
        parts.append(
            "🚫 <b>ירד מהכביש / עבר ביטול סופי</b> 🚫\n"
            + (f"<b>החל מהתאריך:</b> <code>{esc(bitul)}</code>\n" if bitul else "")
        )
    elif status == "inactive":
        parts.append("⏸ <b>רכב לא פעיל / ללא טסט בתוקף</b>\n")
    if data.get("recalls"):
        n = len(data["recalls"])
        parts.append(f"🔴 <b>{'קיים ריקול פתוח' if n == 1 else f'קיימים {n} ריקולים פתוחים'}!</b> פרטים בכפתור למטה.\n")
    return ("\n".join(parts) + "\n") if parts else ""


TITLES = {
    "motorcycle": ("🏍", "תוצאות בדיקה לאופנוע:"),
    "public": ("🚌", "תוצאות בדיקה לרכב ציבורי:"),
    "heavy": ("🚛", "תוצאות בדיקה לרכב כבד / חסר קוד:"),
    "tzama": ("🚜", "תוצאות בדיקה לצמ\"ה:"),
    "private": ("🚗", "תוצאות בדיקה לרכב:"),
}


def _common_tail(data, basic):
    """Lines shared by private/heavy/public templates."""
    out = ""
    out += raw_line("👥", "בעלויות", esc(hands_text(data.get("owners"))) if hands_text(data.get("owners")) else None)
    out += line("🏷", "מקוריות", clean((data.get("history") or {}).get("mkoriut_nm")))
    km = num(data.get("kilometers"))
    out += raw_line("📏", "קילומטראז' (טסט אחרון)", f"<code>{km} ק\"מ</code>" if km else None)
    changes = history_changes(data.get("history"))
    out += line("🛠", "שינויים", ", ".join(changes) if changes else None)
    return out


def _market_lines(data):
    out = ""
    price = data.get("price") or {}
    mehir = num(price.get("mehir"))
    if mehir:
        out += raw_line("💰", "מחיר מחירון (כחדש)", f"₪{mehir}")
    out += line("🏢", "יבואן", clean(price.get("shem_yevuan")))
    count = data.get("model_count") or {}
    active = num(count.get("mispar_rechavim_pailim"))
    inactive = num(count.get("mispar_rechavim_le_pailim"))
    if active or inactive:
        txt = f"{active or 0} פעילים" + (f" · {inactive} לא פעילים" if inactive else "")
        out += line("🔢", "מהדגם והשנתון בארץ", txt)
    return out


def _footer(data, basic):
    carId = str(data.get("plate") or basic.get("mispar_rechev") or "")
    out = ""
    if carId.startswith("9") and carId.endswith("01"):
        out += "⚠️ <b>רכב רשום מחדש</b> ⚠️\n"
    out += raw_line("♿", "תו נכה", disabled_text(data))
    return out


def _public_section(data):
    public = data.get("public") or {}
    if not public:
        return ""
    body = (
        line("📋", "סוג", clean(public.get("sug_rechev_nm")))
        + line("💺", "מספר מקומות", clean(public.get("mispar_mekomot")))
        + raw_line("📝", "תוקף רישיון", test_validity(public.get("tokef_dt")))
        + line("🔴", "סטטוס ביטול", clean(public.get("bitul_nm")) if clean(public.get("bitul_nm")) != "לא מבוטל" else None)
    )
    return f"\n🚌 <b>נתוני רכב ציבורי:</b>\n{body}" if body else ""


def build_main_message(data):
    if not isinstance(data, dict):
        return "לא נמצאו נתונים תקינים."

    basic = data.get("basic") or {}
    model = data.get("model") or {}
    vehicle_type = data.get("vehicle_type", "private")
    status = data.get("status", "active")
    carId = str(data.get("plate") or basic.get("mispar_rechev") or basic.get("mispar_tzama") or "")
    emoji, label = TITLES.get(vehicle_type, TITLES["private"])

    msg = _header(data, vehicle_type)
    msg += f"{emoji} <b>{esc(label)}</b> <code>{esc(carId)}</code>\n"

    if vehicle_type == "tzama":
        msg += line("🏭", "יצרן", clean(basic.get("shilda_totzar_en_nm")) or UNKNOWN)
        msg += line("🚜", "סוג", clean(basic.get("sug_tzama_nm")))
        msg += line("🔖", "דגם", clean(basic.get("degem_nm")))
        msg += line("📅", "שנת ייצור", clean(basic.get("shnat_yitzur")) or UNKNOWN, code=True)
        hp = num(basic.get("koah_sus"))
        msg += line("🐎", "כוח סוס", f"{hp} כ\"ס" if hp else None)
        msg += line("⚖️", "משקל", f"{basic.get('mishkal_ton')} טון" if num(basic.get("mishkal_ton")) else None)
        msg += line("🏗", "כושר הרמה", f"{basic.get('kosher_harama_ton')} טון" if num(basic.get("kosher_harama_ton")) else None)
        msg += line("⛽", "הנעה", clean(basic.get("hanaa_nm")))
        msg += raw_line("📝", "תוקף רישיון", test_validity(basic.get("tokef_date")))
        msg += line("🔢", "מספר שלדה", clean(basic.get("mispar_shilda")), code=True)
        return _truncate(msg + BOT_SIGNATURE)

    manufacturer = clean(basic.get("tozeret_nm")) or UNKNOWN
    engine_cc = num(model.get("nefah_manoa") or basic.get("nefach_manoa"))
    hp = num(model.get("koah_sus"))
    year = clean(basic.get("shnat_yitzur")) or UNKNOWN
    test_html = test_validity(basic.get("tokef_dt")) if status == "active" else None

    if vehicle_type == "motorcycle":
        moto_hp = None
        try:
            kw = float(basic.get("hespek"))
            if kw > 0:
                moto_hp = f"{round(kw * 1.34102)} כ\"ס ({int(kw)} kW)"
        except (TypeError, ValueError):
            pass
        msg += line("🏭", "יצרן", manufacturer)
        msg += line("🏍", "דגם", model_display(basic))
        msg += line("🔩", "נפח מנוע", f"{engine_cc} סמ\"ק" if engine_cc else None)
        msg += line("🐎", "כוח סוס", moto_hp)
        msg += line("📅", "שנת ייצור", year, code=True)
        msg += line("⛽", "סוג דלק", clean(basic.get("sug_delek_nm")))
        msg += line("👤", "בעלות", clean(basic.get("baalut")))
        msg += line("🏷", "מקוריות", clean(basic.get("mkoriut_nm")))
        msg += raw_line("👥", "בעלויות", esc(hands_text(data.get("owners"))) if hands_text(data.get("owners")) else None)
        msg += _footer(data, basic)
        return _truncate(msg + BOT_SIGNATURE)

    if vehicle_type == "heavy":
        mishkal_kolel = num(basic.get("mishkal_kolel"))
        mitan = num(basic.get("mishkal_mitan_harama"))
        msg += line("🏭", "יצרן", manufacturer)
        msg += line("🚛", "דגם", model_display(basic))
        msg += line("⚙️", "מנוע", clean(basic.get("degem_manoa")))
        msg += line("🔩", "נפח מנוע", f"{engine_cc} סמ\"ק" if engine_cc else None)
        msg += line("🐎", "כוח סוס", f"{hp} כ\"ס" if hp else None)
        msg += line("📅", "שנת ייצור", year, code=True)
        msg += line("🛣", "עלייה לכביש", fmt_year_month(basic.get("moed_aliya_lakvish")), code=True)
        msg += line("⛽", "סוג דלק", clean(basic.get("sug_delek_nm")))
        msg += line("⚖️", "משקל כולל", f"{mishkal_kolel} ק\"ג" if mishkal_kolel else None)
        msg += line("📦", "כושר העמסה", f"{mitan} ק\"ג" if mitan else None)
        msg += line("🔗", "גרירה", clean(basic.get("grira_nm")))
        msg += line("🇪🇺", "תקינה", clean(basic.get("tkina_EU")))
        msg += line("💺", "מספר מקומות", clean(basic.get("mispar_mekomot")))
        msg += _common_tail(data, basic)
        msg += _footer(data, basic)
        msg += _public_section(data)
        return _truncate(msg + BOT_SIGNATURE)

    # --- private / commercial / public (incl. taxis that also appear in `public`) ---
    msg += line("🏭", "יצרן", manufacturer)
    msg += line("🚘", "דגם", model_display(basic))
    msg += line("✨", "רמת גימור", clean(basic.get("ramat_gimur")))
    sug_yevu = clean(basic.get("sug_yevu")) or clean((data.get("special_import") or {}).get("sug_yevu"))
    msg += line("🚢", "סוג יבוא", sug_yevu)
    msg += line("📅", "שנת ייצור", year, code=True)
    msg += line("🛣", "עלייה לכביש", fmt_year_month(basic.get("moed_aliya_lakvish")), code=True)
    msg += line("🎨", "צבע", clean(basic.get("tzeva_rechev")))
    fuel = clean(basic.get("sug_delek_nm"))
    tech = propulsion(model)
    msg += line("⛽", "דלק", f"{fuel} · {tech}" if fuel and tech else (fuel or tech))
    specs = [s for s in (
        f"{engine_cc} סמ\"ק" if engine_cc else None,
        f"{hp} כ\"ס" if hp else None,
        gearbox(model),
    ) if s]
    msg += line("⚙️", "מנוע", " · ".join(specs) if specs else None)
    msg += line("👤", "בעלות", clean(basic.get("baalut")))
    msg += raw_line("📝", "טסט בתוקף עד", test_html)
    if status != "active":
        msg += line("📝", "תוקף אחרון", fmt_date(basic.get("tokef_dt")), code=True)
    msg += line("🔍", "מבחן אחרון", fmt_date(basic.get("mivchan_acharon_dt")), code=True)
    msg += _common_tail(data, basic)
    msg += _market_lines(data)
    msg += _footer(data, basic)
    msg += _public_section(data)
    return _truncate(msg + BOT_SIGNATURE)


# ---------------------------------------------------------------------------
# Detail views (inline buttons)
# ---------------------------------------------------------------------------
def build_spec_message(data):
    """Technical spec + safety view. Returns None if there's nothing worth showing."""
    if data.get("vehicle_type") == "tzama":
        return None  # everything known about heavy equipment is already in the main message
    basic = data.get("basic") or {}
    model = data.get("model") or {}
    plate = data.get("plate")

    tech = ""
    tech += line("🌍", "ארץ ייצור", clean(model.get("tozeret_eretz_nm")) or clean(basic.get("tozeret_eretz_nm")))
    tech += line("🚙", "מרכב", clean(model.get("merkav")))
    tech += line("🚪", "דלתות", clean(model.get("mispar_dlatot")))
    tech += line("💺", "מושבים", clean(model.get("mispar_moshavim")))
    tech += line("⚙️", "דגם מנוע", clean(basic.get("degem_manoa")))
    cc = num(model.get("nefah_manoa"))
    tech += line("🔩", "נפח מנוע", f"{cc} סמ\"ק" if cc else None)
    hp = num(model.get("koah_sus"))
    tech += line("🐎", "כוח סוס", f"{hp} כ\"ס" if hp else None)
    tech += line("🕹", "תיבת הילוכים", gearbox(model))
    tech += line("🛞", "הנעה", clean(model.get("hanaa_nm")) or clean(basic.get("hanaa_nm")))
    tech += line("🔋", "טכנולוגיית הנעה", clean(model.get("technologiat_hanaa_nm")))
    tech += line("⛽", "דלק", clean(model.get("delek_nm")))
    weight = num(model.get("mishkal_kolel"))
    tech += line("⚖️", "משקל כולל", f"{weight} ק\"ג" if weight else None)
    height = num(model.get("gova"))
    tech += line("📐", "גובה", f"{height} מ\"מ" if height else None)
    tow_b = num(model.get("kosher_grira_im_blamim"))
    tow_nb = num(model.get("kosher_grira_bli_blamim"))
    if tow_b or tow_nb:
        tech += line("🔗", "כושר גרירה", " / ".join(filter(None, [
            f"{tow_b} ק\"ג עם בלמים" if tow_b else None,
            f"{tow_nb} ק\"ג בלי בלמים" if tow_nb else None,
        ])))
    front = clean(basic.get("zmig_kidmi")) or clean(basic.get("mida_zmig_kidmi"))
    rear = clean(basic.get("zmig_ahori")) or clean(basic.get("mida_zmig_ahori"))
    front, rear = (t.replace("\\", "/") if t else t for t in (front, rear))
    tires = None
    if front or rear:
        tires = front if front == rear or not rear else (f"{front} / {rear}" if front else rear)
    tech += line("🛞", "צמיגים", tires, code=True)
    tech += line("🔢", "מספר שלדה (VIN)", clean(basic.get("misgeret")) or clean(basic.get("mispar_shilda")), code=True)
    co2 = num(model.get("CO2_WLTP")) or num(model.get("kamut_CO2"))
    tech += line("🌫", "פליטת CO2", f"{co2} גר'/ק\"מ" if co2 else None)
    tech += line("🌿", "קבוצת זיהום", clean(basic.get("kvutzat_zihum")) or clean(model.get("kvutzat_zihum")))
    tech += line("📊", "מדד ירוק", num(model.get("madad_yarok")))

    safety = ""
    airbags = num(model.get("mispar_kariot_avir"))
    safety += line("🎈", "כריות אוויר", airbags)
    score = clean(basic.get("ramat_eivzur_betihuty")) or clean(model.get("ramat_eivzur_betihuty"))
    safety += line("🛡", "רמת אבזור בטיחותי", score)
    nikud = clean(model.get("nikud_betihut"))
    safety += line("⭐️", "ניקוד בטיחות", nikud)
    systems = [label for key, label in SAFETY_SYSTEMS if is_on(model.get(key))]
    if systems:
        safety += "✅ " + "\n✅ ".join(esc(s) for s in systems) + "\n"
    comfort = [label for key, label in COMFORT if is_on(model.get(key))]
    windows = num(model.get("mispar_halonot_hashmal"))
    if windows:
        comfort.append(f"{windows} חלונות חשמל")

    # Don't offer a near-empty view (e.g. only country + VIN)
    if tech.count("\n") + safety.count("\n") + len(comfort) < 3:
        return None

    msg = f"🔧 <b>מפרט טכני ובטיחות</b> – <code>{esc(plate)}</code>\n\n"
    if tech:
        msg += tech
    if safety:
        msg += "\n🛡 <b>בטיחות:</b>\n" + safety
    if comfort:
        msg += "\n🎛 <b>אבזור:</b> " + esc(", ".join(comfort)) + "\n"
    return _truncate(msg)


def build_owners_message(data):
    owners = data.get("owners")
    if not owners or not owners.get("timeline"):
        return None
    msg = f"👥 <b>היסטוריית בעלויות</b> – <code>{esc(data.get('plate'))}</code>\n"
    msg += f"סה\"כ: <b>{owners['hands']}</b> ידיים (לא כולל סוחרים)\n\n"
    for entry in owners["timeline"]:
        date = fmt_year_month(entry.get("date")) or "?"
        kind = esc(entry.get("type") or "?")
        if entry.get("hand"):
            msg += f"🔹 <code>{esc(date)}</code> – יד {entry['hand']}: {kind}\n"
        else:
            msg += f"▫️ <code>{esc(date)}</code> – {kind}\n"
    return _truncate(msg)


def build_recalls_message(data):
    recalls = data.get("recalls") or []
    if not recalls:
        return None
    msg = f"🔴 <b>ריקולים פתוחים</b> – <code>{esc(data.get('plate'))}</code>\n"
    for r in recalls:
        d = r.get("details") or {}
        msg += "\n"
        msg += line("🆔", "מספר ריקול", clean(r.get("RECALL_ID")), code=True)
        msg += line("📋", "סוג", clean(r.get("SUG_RECALL")) or clean(d.get("SUG_RECALL")))
        msg += line("🔧", "מערכת", clean(r.get("SUG_TAKALA")) or clean(d.get("SUG_TAKALA")))
        msg += line("📝", "תיאור", clean(r.get("TEUR_TAKALA")) or clean(d.get("TEUR_TAKALA")))
        msg += line("📅", "נפתח", fmt_date(r.get("TAARICH_PTICHA")), code=True)
        msg += line("🛠", "אופן תיקון", clean(d.get("OFEN_TIKUN")))
        msg += line("🏢", "יבואן", clean(d.get("YEVUAN_TEUR")))
        msg += line("📞", "טלפון", clean(d.get("TELEPHONE")))
        site = clean(d.get("WEBSITE"))
        if site:
            url = site.lower()
            if not url.startswith("http"):
                url = "https://" + url
            msg += f"🌐 <a href=\"{html.escape(url, quote=True)}\">אתר היבואן</a>\n"
    msg += "\nיש לפנות ליבואן לתיקון ללא עלות."
    return _truncate(msg)


VIEWS = {
    "spec": build_spec_message,
    "owners": build_owners_message,
    "recalls": build_recalls_message,
}

BUTTON_LABELS = {
    "spec": "🔧 מפרט ובטיחות",
    "owners": "👥 ידיים קודמות",
    "recalls": "🔴 פרטי ריקול",
}


def build_view(data, view):
    """Return (text, keyboard) for a view name ('main' or one of VIEWS)."""
    if view != "main" and view in VIEWS:
        text = VIEWS[view](data)
        if text:
            return text, build_keyboard(data, current=view)
    return build_main_message(data), build_keyboard(data, current="main")


def build_keyboard(data, current="main"):
    plate = data.get("plate")
    buttons = []
    if current == "main":
        # Only offer detail buttons that actually have content
        order = ["recalls", "spec", "owners"]
        for view in order:
            if view == "owners":
                owners = data.get("owners") or {}
                if len(owners.get("timeline") or []) < 2:
                    continue  # a single owner has no interesting timeline
            if VIEWS[view](data):
                buttons.append(InlineKeyboardButton(BUTTON_LABELS[view], callback_data=f"v|{plate}|{view}"))
    else:
        buttons.append(InlineKeyboardButton("↩️ חזרה לסיכום", callback_data=f"v|{plate}|main"))

    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    if current == "main" and data.get("vehicle_type") != "tzama":
        rows.append([InlineKeyboardButton("🚨 בדיקת רכב גנוב (משטרה)", url=STOLEN_CAR_URL)])
    return InlineKeyboardMarkup(rows) if rows else None
