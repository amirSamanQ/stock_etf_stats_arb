# آربیتراژ آماری بین صندوق‌های سهامی

صندوق‌ها: اطلس، آگاس، تکپاد، هامون، انار، فیروزه (`arb/funds.py`).

## گام ۱ — دریافت و ادغام اردربوک ۵ دقیقه‌ای

```bash
pip install -r requirements.txt
python scripts/fetch_orderbooks.py                         # ۱۲۰ روز اخیر
python scripts/fetch_orderbooks.py --start 2025-06-01 --end 2025-12-10
python scripts/fetch_orderbooks.py --offline               # ساخت دوباره فقط از کش
```

tsetmc فقط به IP ایران جواب می‌دهد (VPN خاموش).

برای هر روز معاملاتی و هر زمان شبکه (۰۹:۰۵، ۰۹:۱۰، …، ۱۲:۳۰ به وقت تهران)
اردربوکی که در آن لحظه برقرار بوده برداشته می‌شود (آخرین به‌روزرسانی هر ردیف تا آن لحظه،
از `cdn.tsetmc.com/api/BestLimits/{insCode}/{YYYYMMDD}`).
اگر صندوقی در آن لحظه داده نداشته باشد (معامله نشده، متوقف، هنوز درج نشده،
خطای دریافت، یا یک سمت دفتر خالی) مقدار `NaN` است.

خروجی‌ها در `data/`:

| فایل | محتوا |
|---|---|
| `orderbook_5min_wide.csv` | جدول ادغام‌شده: `ts, date` و برای هر صندوق `<fund>_bid_1..5`, `_bid_vol_i`, `_ask_i`, `_ask_vol_i`, `_mid`, `_spread_pct`, `_age_s` |
| `orderbook_5min_long.csv` | همان داده، یک سطر برای هر (زمان، صندوق) |
| `coverage_5min.csv` | برای هر صندوق و روز: تعداد بازه‌های دارای دفتر دوطرفه و میانه اسپرد |
| `instruments.json` | insCode هر نماد |
| `raw/<insCode>/<YYYYMMDD>.json` | پاسخ خام tsetmc (کش؛ اجرای دوباره درخواست نمی‌فرستد) |

- `mid` فقط وقتی هر دو سمت ردیف اول هست؛ وگرنه `NaN`. (صف خرید/فروش در گام ۲ بررسی می‌شود.)
- `age_s` ثانیه‌های گذشته از آخرین تغییر دفتر است، برای تشخیص داده‌ی کهنه در گام ۲.

```bash
python -m pytest tests
```

## کیفیت‌سنجی استاندارد داده

```bash
python check_quality.py data                 # پوشه‌ای که orderbook_5min_wide.csv دارد
python check_quality.py data.zip             # یا zip همان پوشه
```

فقط pandas و numpy لازم دارد. همه‌ی بررسی‌ها کد دارند (S ساختار، M داده‌ی گم‌شده،
B سلامت دفتر، F کهنگی/تکرار، P پرش قیمت) و آستانه‌ها آرگومان‌اند
(`--spread-max`، `--stale-min`، `--jump-intraday`، `--jump-overnight`، …).
فهرست کامل در توضیح ابتدای `check_quality.py` است.

یک بار «قابل‌استفاده» است اگر جلسه فعال باشد، هر دو سمت دفتر باشد، دفتر متقاطع نباشد
و اسپرد ≤ `--spread-max` باشد.

خروجی در `<input>/quality/`: `summary.csv` (نمره‌ی PASS/WARN/FAIL هر صندوق)،
`fund_day.csv` (وضعیت هر صندوق در هر روز)، `issues.csv` (همه‌ی موارد پرچم‌خورده)،
`market_days.csv` (روزهای بسته‌ی بازار)، `report.md` (گزارش خوانا).

گزارش داده‌ی ۲۰۲۵-۰۱ تا ۲۰۲۶-۱۲: `reports/quality_2025-01_2026-12/report.md`.
