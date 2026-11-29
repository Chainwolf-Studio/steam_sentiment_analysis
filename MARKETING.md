# Colectarea jocurilor cu AI declarat pentru promovare

Workflow: **Steam marketing AI**, separat de colectorul catalogului complet.
Nu necesită o cheie Steam și nu reia catalogul de 199.000 de aplicații.

## Sursa și selecția

Sursa este Excelul `steam ai disclosure.xlsx` furnizat de utilizator: 15.407
AppID-uri unice, snapshot colectat la 9 noiembrie 2026. Seedul arhivat păstrează
numai candidatele lexicale despre promovare/pagina magazinului, cu textul exact,
regula aplicată și numărătorile originale. Nu conține date de autentificare.
`data/marketing_source.json` documentează hashul inputului și numărătorile.

`marketing_rules.py` aplică un screening conservator. `included` înseamnă
afirmație aparent pozitivă în AI disclosure, nu confirmare umană. Negațiile,
utilizările condiționale, modificate sau contradictorii merg în audit. Numai
`included` emite cereri de îmbogățire. Verificarea umană rămâne necesară înaintea
analizei științifice. Nu se presupune că utilizarea este exclusiv pentru promovare.
Declarația clasificată este cea din snapshotul sursă, nu o reconstrucție istorică
a datei la care AI a început să fie utilizat.

## Date colectate

- Genuri, dezvoltatori, publisheri, tipul aplicației, Early Access, gratuit/preț.
- Urmăritori Steam: numărul de membri ai grupului jocului, conform documentației
  Valve: https://partner.steamgames.com/doc/marketing/followers . Se păstrează
  separat contoarele XML de la rădăcină și groupDetails; diferențele de cache sunt marcate.
- Website, Instagram, TikTok, X/Twitter, Discord și Bluesky publicate în secțiunile
  jocului de pe Steam sau în descrierea appdetails. Nu sunt urmărite linkurile
  globale ale Steam din footer. Linkfilter este decodat fără navigare la destinație.
- Număr nou de recenzii din `summary_filtered`, separat de snapshotul inițial.
- Data și sursa fiecărei colectări, erorile și progresul.

Nu sunt colectate numere de urmăritori de pe platformele sociale externe.
Nu sunt explorate site-urile externe. O adresă negăsită în Steam nu dovedește
inexistența contului. Fiecare cont poate aparține jocului, studioului ori publisherului;
acest domeniu trebuie verificat manual. Linkurile repetate între jocuri sunt marcate.
Datele indisponibile rămân goale cu stări explicite; nu sunt transformate în zero.
Jocurile cu zero recenzii sunt păstrate. Nu se stochează ID-urile membrilor Steam.

## Rulare și reluare

Publicarea seedului pe main declanșează prima colectare. Ulterior:
Actions → Steam marketing AI → Run workflow. Poți închide calculatorul.

Descarcă artifactul **steam-marketing**. `steam_marketing.xlsx` conține:
**Ghid**, **Jocuri marketing**, **Selecție**, **Surse linkuri**. Foaia Selecție
include și intrările excluse/ambigue pentru audit, fără a le îmbogăți.

Pentru reluare, completează `resume_run_id` cu ID-ul rulării precedente.
SQLite păstrează progresul; scriptul exportă și la întrerupere controlată.
`retry_errors` reîncearcă intrările care nu au toate sursele disponibile.
O oprire forțată înainte de upload poate pierde progresul ultimei rulări.

Local:

```bash
python -m pip install openpyxl==3.1.5
python -m unittest discover -s tests -v
python steam_marketing.py --limit 10
python steam_marketing.py
python steam_marketing.py --export-only
```

Rularea respectă pauze separate pe endpoint, reîncearcă erorile tranzitorii și
salvează rezultatele după fiecare joc. Nu poate garanta disponibilitatea permanentă
a endpointurilor publice Steam, a căror structură se poate schimba.

## Reluare automată și repararea urmăritorilor

Workflow-ul caută automat cel mai recent artifact steam-marketing neexpirat
cu aceeași listă de intrare. resume_run_id permite alegerea explicită a altei
rulări. Progresul SQLite se restaurează înainte de colectare.

Se procesează întâi jocurile încă necolectate, apoi se reîncearcă numai sursa
urmăritorilor pentru înregistrările care au eșuat. Genurile și linkurile deja
colectate nu sunt descărcate din nou în această reparare. Cererile către
Steam Community sunt distanțate cu minimum 4 secunde; erorile păstrează codul
HTTP când este disponibil. Limita internă este de 5 ore și 10 minute, cu
timp separat pentru export și upload. O limită atinsă produce rezultate
parțiale salvate, nu dovedește că toate câmpurile sunt complete.
