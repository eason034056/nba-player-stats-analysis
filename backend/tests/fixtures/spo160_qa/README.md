# SPO-160 QA fixtures

synthetic: true

These files are drawn for the uncommitted QA patch. They are not official
NBA injury-report PDFs. The player name (`Quill, Nia`), the teams
(`Quill City Horns`, `Zest Harbor Kites`), and the matchups (`QCH@ZHK`,
`ZHK@QCH`) are made up. HTTP bodies are a short XML 403, an HTML block
page, and a plain retry body. Nothing here was downloaded from NBA.com
or BALLDONTLIE.

`report_*.bin` is a one-page PDF produced in memory. The extension is
`.bin` so a checkout does not track a `*.pdf` name. Tests load the bytes
from this directory. They do not call reportlab.
