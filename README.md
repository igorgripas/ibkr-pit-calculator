# IBKR PIT Calculator

Скрипт для підготовки даних до польської податкової декларації **PIT-38** + **PIT/ZG** на основі виписок Interactive Brokers.

## Що робить

- Парсить CSV-виписки IBKR (російськомовні заголовки)
- Витягує: продажі акцій, дивіденди, withholding tax, відсотки, Forex P&L
- Знаходить оригінальні лоти купівлі за попередні роки (FIFO)
- Завантажує курси NBP з API (з кешем)
- Перераховує все в PLN (курс з робочого дня перед транзакцією — Art. 11a ust. 1 ustawy o PIT)
- Рахує базис per-lot (кожний лот купівлі по курсу з дня купівлі)
- Генерує звіт, CSV з деталями, README та покрокову інструкцію для e-PIT

## Що рахує

| Податок | Що входить | Ставка |
|---------|-----------|--------|
| PIT-38, Sekcja C-E | Zyski kapitałowe (продаж акцій) | 19% |
| PIT-38, Sekcja G | Дивіденди та відсотки з-за кордону (ryczałt) | 19% |
| PIT/ZG | Додаток — закордонні доходи (тільки capital gains) | — |

**Forex P&L** не включається в податок — це конвертації валют при поповненні рахунку, а не спекулятивний трейдинг.

## Вимоги

- Python 3.8+
- Доступ до інтернету (API NBP)
- Виписки IBKR у форматі CSV

## Використання

```bash
# Покласти CSV файли від IBKR в одну папку зі скриптом
# Формат назв: U1234567_YYYYMMDD_YYYYMMDD.csv

# Запуск для конкретного року
python3 pit_calculator.py 2025

# Або автовизначення останнього року
python3 pit_calculator.py
```

## Результати

Скрипт створює папку `YYYY/` з файлами:

| Файл | Опис |
|------|------|
| `pit_YYYY_report.txt` | Повний текстовий звіт з деталями |
| `pit_YYYY_details.csv` | Всі транзакції в CSV |
| `epit_instrukcja_YYYY.txt` | Покрокова інструкція для e-PIT на podatki.gov.pl |
| `README.txt` | Короткий опис з сумами для декларації |
| `nbp_cache.json` | Кеш курсів NBP |

## Позиції в декларації

### PIT-38

| Позиція | Поле |
|---------|------|
| poz. 22 | Przychód (дохід від продажу акцій) |
| poz. 23 | Koszty uzyskania przychodów (базис + комісії) |
| poz. 35 | Podatek 19% (авто) |
| poz. 46 | Zryczałtowany podatek krajowy (0 якщо тільки закордонні) |
| poz. 47 | Zryczałtowany podatek від закордонних дивідендів/відсотків |
| poz. 48 | Podatek zapłacony za granicą (US WHT) |
| poz. 49 | Різниця (47 − 48) (авто) |
| poz. 51 | PODATEK DO ZAPŁATY (авто) |

### PIT/ZG

| Позиція | Поле |
|---------|------|
| poz. 6 | Kraj (Stany Zjednoczone Ameryki) |
| poz. 29 | Dochód uzyskany za granicą |
| poz. 30 | Podatek zapłacony za granicą |

## Налаштування

В скрипті потрібно змінити `ACCOUNT_ID` на свій номер рахунку IBKR:

```python
ACCOUNT_ID = "U1234567"  # ← ваш номер
```

## Ліцензія

MIT
