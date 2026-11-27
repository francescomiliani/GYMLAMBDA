---
title: Orari della palestra
type: reference
status: canonical
owner: gymbooking
last-verified: 2026-11-27
relevant-code:
  - lambda_function/timetable.py
---

# Orari della palestra

Fonte primaria: portale Sportrick (`GetActivitySchedule`), consultato dinamicamente da `/orari` (con cache in DynamoDB). La foto dell'avviso affisso in palestra ([orari-palestra-2026-11.png](orari-palestra-2026-11.png)) è il riferimento storico iniziale; il portale resta la fonte di verità per corsi, disponibilità e orari reali. Il venerdì alle 13:30 il corso sul portale è `Mobility` (verificato il 2026-11-27).

![Orari sala attrezzi e sala corsi](orari-palestra-2026-11.png)

## Sala attrezzi (lunedi' - venerdi')

| Fascia | Orario | Inizio usato dal bot |
|---|---|---|
| Mattina | 07:00 - 09:00 | `07:00` |
| Pranzo | 12:30 - 14:30 | `12:30` |
| Sera | 18:15 - 20:15 | `18:15` |

## Sala corsi (verificati sul portale il 2026-11-27)

| Orario | Lun | Mar | Mer | Gio | Ven |
|---|---|---|---|---|---|
| 08:00 - 09:00 | | Functional Training | | Cross Training | |
| 12:30 - 13:30 | | | | | Cross Training |
| 13:00 - 14:00 | GAG | Total Body | Cross Training | Functional Training | |
| 13:30 - 14:30 | | | | | Mobility |
| 18:30 - 19:30 | Functional Training | Yoga | Total Body | Pilates | Functional Training |

## Uso nel bot

- `/orari` legge e mette in cache (24 ore, con pulsante di aggiornamento manuale) gli orari della sala attrezzi e dei corsi dal portale Sportrick, usando questa tabella come fallback offline.
- `/prefs` imposta, per giorno della lezione, gli orari della sala attrezzi in ordine di
  priorita' (vedi `docs/architecture/telegram-bot-aws.md`, sezione Preferenze e fallback).
