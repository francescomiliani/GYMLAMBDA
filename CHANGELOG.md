# Registro delle modifiche

Questo changelog descrive i cambiamenti rilevanti per chi usa GymBooking. Le funzionalità nello storico non hanno una versione associata: la loro presenza nel codice non indica da sola se o quando siano state distribuite.

## Non rilasciato

Rigenerato dai commit `20fea9a`..`e9ec8a3`, nel formato italiano del repository.

### Novità

- **Orari dal portale:** `/orari` legge la griglia reale di sala attrezzi e corsi dal portale Sportrick, la conserva in cache per 24 ore e offre un pulsante per aggiornarla subito. Il venerdì alle 13:30 ora c'è `Mobility` al posto di Functional Training.
- **Cancellazione automatica del ripiego:** quando la prima scelta in lista d'attesa viene confermata, il controllo periodico cancella da solo il ripiego sala attrezzi di priorità inferiore (per esempio le 07:00 se passano le 08:00), lo toglie da Google Calendar e avvisa su Telegram. Per corsi o altri impegni restano i pulsanti manuali.

### Miglioramenti

- **Messaggi Telegram uniformi:** prenotazione, cancellazione e lista d'attesa usano schede multi-riga con emoji. Lo stesso stile vale per la didascalia di `palestra.ics`, per `/schedule`, `/status`, `/bookings`, per le conferme e per gli avvisi su azioni già ricevute, che non mostrano più dati grezzi.
- **File `.ics` coerente con Google Calendar:** riporta il titolo reale dell'attività, un identificativo univoco della prenotazione (niente duplicati) e i promemoria a 12 ore e 1 ora. Il messaggio di conferma indica l'esito della sincronizzazione con Google Calendar e arriva prima del file. Google Calendar ignora il colore dei file `.ics` importati a mano: gli eventi verdi richiedono il collegamento OAuth attivo.
- **Rinnovo di Google Calendar più semplice:** lo script locale riusa le credenziali già salvate e sceglie una porta libera.
- **Attività e impegni più leggibili:** orari, durata, lista d'attesa, tipo di servizio e possibilità di cancellare sono mostrati in modo chiaro.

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
