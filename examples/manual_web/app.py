"""A disposable browser/API/SQLite example, not the shared platform portal."""

import json
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Manual sandbox example</title>
  <style>
    body { font: 16px system-ui, sans-serif; max-width: 720px; margin: 3rem auto; padding: 0 1rem; color: #172033; background: #f5f7fb; }
    main { background: white; padding: 2rem; border: 1px solid #dce2ed; border-radius: 12px; }
    h1 { margin-top: 0; } label { display: block; margin-bottom: .5rem; }
    input { box-sizing: border-box; padding: .7rem; width: 100%; margin-bottom: 1rem; }
    button { padding: .6rem 1rem; cursor: pointer; margin-right: .5rem; }
    li { padding: .4rem 0; overflow-wrap: anywhere; }
    #status { min-height: 1.5rem; } .hint { color: #4a5870; line-height: 1.5; }
  </style>
</head>
<body>
<main>
  <h1>Manual sandbox example</h1>
  <p class="hint">Add a note, refresh the page, and inspect the API. Notes live in this
  sandbox's SQLite database. Reset clears them; stopping the session deletes the database.</p>
  <form id="note-form">
    <label for="note">Test note</label>
    <input id="note" name="note" maxlength="200" required autocomplete="off">
    <button type="submit">Add note</button>
    <button id="reset" type="button">Reset test data</button>
  </form>
  <p id="status" role="status" aria-live="polite"></p>
  <h2>Saved notes</h2>
  <ul id="notes"></ul>
  <p><a href="/api/notes">View notes API</a> | <a href="/health">Check application health</a></p>
  <p class="hint">This is the application under test, not a team portal. Use the runner's
  stop-session command when finished, or let the session expire.</p>
</main>
<script>
  const status = document.getElementById('status');
  const input = document.getElementById('note');
  async function request(path, options) {
    const response = await fetch(path, options);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Request failed');
    return data;
  }
  async function refresh() {
    const data = await request('/api/notes');
    const list = document.getElementById('notes');
    list.replaceChildren();
    for (const note of data.notes) {
      const item = document.createElement('li');
      item.textContent = note.id + '. ' + note.text;
      list.appendChild(item);
    }
    if (data.notes.length === 0) {
      const item = document.createElement('li');
      item.textContent = 'No notes yet.';
      list.appendChild(item);
    }
  }
  async function update(path, body, message) {
    try {
      await request(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
      await refresh();
      status.textContent = message;
      return true;
    } catch (error) {
      status.textContent = 'Error: ' + error.message;
      return false;
    }
  }
  document.getElementById('note-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    if (await update('/api/notes', {text: input.value}, 'Note saved. Refreshing the page will keep it.')) input.value = '';
  });
  document.getElementById('reset').addEventListener('click', () => update('/api/reset', {}, 'Test data reset.'));
  refresh().catch(error => { status.textContent = 'Error: ' + error.message; });
</script>
</body>
</html>
"""


def create_server(address: tuple[str, int], database: Path) -> ThreadingHTTPServer:
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, text TEXT NOT NULL)")

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status: int, data: dict) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path == "/":
                body = PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            try:
                with closing(sqlite3.connect(database)) as connection:
                    if path == "/health":
                        connection.execute("SELECT COUNT(*) FROM notes").fetchone()
                        self.reply(200, {"status": "ok"})
                    elif path == "/api/notes":
                        rows = connection.execute("SELECT id,text FROM notes ORDER BY id").fetchall()
                        self.reply(200, {"notes": [{"id": row[0], "text": row[1]} for row in rows]})
                    else:
                        self.reply(404, {"error": "Not found."})
            except sqlite3.Error as exc:
                self.log_error("Database request failed: %s", exc)
                self.reply(500, {"error": "Database request failed. Inspect the application log."})

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            if path not in ("/api/notes", "/api/reset"):
                self.reply(404, {"error": "Not found."})
                return
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                self.reply(415, {"error": "Use Content-Type: application/json."})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 1 <= size <= 4096:
                    self.reply(400, {"error": "Supply a JSON body of at most 4096 bytes."})
                    return
                data = json.loads(self.rfile.read(size))
            except ValueError:
                self.reply(400, {"error": "Invalid JSON request."})
                return
            if not isinstance(data, dict):
                self.reply(400, {"error": "The request must be a JSON object."})
                return
            if path == "/api/notes":
                text = data.get("text")
                if set(data) != {"text"} or not isinstance(text, str) or not 1 <= len(text.strip()) <= 200:
                    self.reply(400, {"error": "Supply text containing 1 to 200 non-whitespace characters."})
                    return
            elif data:
                self.reply(400, {"error": "Reset accepts an empty JSON object."})
                return
            try:
                with closing(sqlite3.connect(database)) as connection, connection:
                    connection.execute("BEGIN IMMEDIATE")
                    if path == "/api/reset":
                        connection.execute("DELETE FROM notes")
                        response, status = {"notes": []}, 200
                    else:
                        if connection.execute("SELECT COUNT(*) FROM notes").fetchone()[0] >= 1000:
                            self.reply(409, {"error": "The example holds at most 1000 notes. Reset the test data."})
                            return
                        cursor = connection.execute("INSERT INTO notes(text) VALUES(?)", (data["text"].strip(),))
                        response, status = {"id": cursor.lastrowid, "text": data["text"].strip()}, 201
                self.reply(status, response)
            except sqlite3.Error as exc:
                self.log_error("Database request failed: %s", exc)
                self.reply(500, {"error": "Database request failed. Inspect the application log."})

    return ThreadingHTTPServer(address, Handler)


if __name__ == "__main__":
    with create_server(("0.0.0.0", 8080), Path("/tmp/manual-sandbox.sqlite3")) as server:
        print("Manual test application ready on port 8080.", flush=True)
        server.serve_forever()
