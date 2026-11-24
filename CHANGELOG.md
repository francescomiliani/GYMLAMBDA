# Registro delle modifiche

Questo changelog descrive i cambiamenti rilevanti per chi usa GymBooking. Le funzionalità nello storico non hanno una versione associata: la loro presenza nel codice non indica da sola se o quando siano state distribuite.

## Non rilasciato

- **Lettura più chiara delle attività e degli impegni nel bot Telegram:** mostra in modo più leggibile orari, durata, lista d'attesa, tipo di servizio e possibilità di cancellazione o conferma. Gli esiti booleani non vengono più presentati come valori grezzi.

## Storico non versionato

- **Pacchetto della skill GymBooking:** aggiunto uno script per creare il file `.skill` della skill.
- **Gestione infrastruttura con Terraform:** le risorse AWS del bot sono descritte e gestite tramite Terraform; documentata la migrazione dallo stack SAM.
- **Lista d'attesa automatica:** il guard può provare orari di ripiego e iscrivere alla lista d'attesa della prima scelta. Un controllo periodico rileva le promozioni e invia un avviso Telegram; gli impegni promossi vengono aggiunti a Google Calendar e accompagnati da un file `.ics`.
- **Automazione delle prenotazioni settimanali:** il bot supporta preferenze di giorno e orario, fallback e salto delle lezioni; può prenotare gli appuntamenti della settimana secondo le preferenze.
- **Calendario personale:** gli impegni confermati possono essere scritti in Google Calendar. È disponibile anche un file `.ics` come alternativa.
- **Comandi e menu Telegram:** consultazione di attività, calendario e impegni; gestione di preferenze, skip e stato dell'automazione, con conferma per le operazioni che modificano le prenotazioni.
- **Bot Telegram locale:** introdotto un bot con pianificazione locale e database SQLite, oltre al bot interattivo gestito nell'ambiente AWS.
- **Client Sportrick e notifiche:** supporto per consultare corsi e impegni, prenotare e cancellare lezioni, rifiutare lezioni al completo e inviare notifiche email tramite SNS dopo una prenotazione confermata.
- **Date e orari:** i calcoli di data seguono il fuso `Europe/Rome`; gli orari alternativi sono opzionali.
- **Diagnostica e documentazione:** le risposte del portale e i rifiuti dei comandi sono più informativi; aggiunte guide, procedure e informazioni sui costi e sull'architettura.

## Convenzione per le versioni e i rilasci

Una versione si assegna soltanto quando viene decisa esplicitamente un'uscita: in quel momento il contenuto pertinente passa da **Non rilasciato** alla sezione con la versione assegnata. I tag Git identificano il sorgente; non attestano da soli un deploy AWS, che va verificato separatamente.
