"""
Reference data collected for Phase 2 (auto-entry into Cash On Tab):
maps each tracked supplier email domain to the exact name that supplier is
registered under as a ספק inside Cash On Tab, so the future write-automation
can select the right one without asking Kateryna each time.

Not used by the Gmail-read/parse pipeline (Phase 1) -- gmail_client.py's
SUPPLIER_DOMAINS is the list that actually drives which emails get picked up.
"""

SUPPLIER_CASHONTAB_NAMES = {
    "hadarrosen.com": "הדר רוזן",
    "emi-1.com": "אי.אם.איי מערכות שטיפה",
    "moshaev-inv.com": "וואש סנטר",
    "pavilion-spark.co.il": "ביתן ספארק סחר בע\"מ",
    "victoriascent.co.il": "ויקטוריה מוצרי ריח בע\"מ",
    # Best guess from the sender display name on their e-invoice emails --
    # not yet confirmed against Cash On Tab's actual ספק list (2026-08-31).
    "grow.security": "אמפייר אס",
    # Best guess from the name printed on the invoice PDF itself -- not yet
    # confirmed against Cash On Tab's actual ספק list (2026-09-24). Both
    # invoice-one.com and morning.co are shared e-invoicing platforms other
    # suppliers could also use, so if a different supplier's invoices start
    # arriving through the same domain, this entry (and the domain-keyed
    # line-item parser in invoice_ingest.py) would need to become
    # supplier-aware instead of purely domain-based.
    "invoice-one.com": "פטרוטק בע\"מ",
    "morning.co": "ברקו סנטס בע\"מ",
    "zbeda.com": "גלאור בע\"מ",
    # In Cash On Tab as ספק code 11, "פוגל אופנה ואביזרים לרכב" (Kateryna
    # 2026-12-06). Invoices come from ilanline64@gmail.com, see
    # gmail_client.SENDER_ALIASES.
    "fogel.co.il": "פוגל אופנה ואביזרים לרכב",
    # Name printed on the invoice -- not yet confirmed against Cash On Tab's
    # ספק list (2026-12-02). Invoices come from debit@ledico.com, see
    # gmail_client.SENDER_ALIASES.
    "ledico.com": "לדיקו בע\"מ",
}

# Cash On Tab's own ספק search sometimes doesn't match SUPPLIER_CASHONTAB_NAMES
# verbatim (e.g. the supplier is registered under a plain code, or a
# differently-spelled name) -- this overrides what cashontab_bot.py actually
# searches with, per domain, while SUPPLIER_CASHONTAB_NAMES above stays the
# readable name shown in the מלАי supplier filter.
SUPPLIER_CASHONTAB_SEARCH_OVERRIDES = {
    # Registered in Cash On Tab under supplier code 5, not under the name in
    # SUPPLIER_CASHONTAB_NAMES -- searching that name returned zero matches
    # live (confirmed by Kateryna 2026-08-27). Search by code instead.
    "victoriascent.co.il": "5",
    # "פטרוטק בע\"מ" (a guess from the invoice PDF) returned zero matches
    # live 2026-09-29 -- Kateryna confirmed its ספק code in Cash On Tab is
    # 500030.
    "invoice-one.com": "500030",
    # גלאור בע"מ -- ספק code 500019 in Cash On Tab (Kateryna 2026-10-26).
    "zbeda.com": "500019",
    # פוגל אופנה ואביזרים לרכב -- ספק code 11 in Cash On Tab; he was only just
    # added there (Kateryna 2026-12-06).
    "fogel.co.il": "11",
}


def cashontab_search_value(domain):
    """What cashontab_bot.py should actually type into the ספק search box
    for this supplier domain -- an override (code or corrected spelling) if
    one's needed, otherwise the same name shown in the מלАי supplier
    filter."""
    return SUPPLIER_CASHONTAB_SEARCH_OVERRIDES.get(domain) or SUPPLIER_CASHONTAB_NAMES.get(domain)
