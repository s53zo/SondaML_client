"""Desktop view for the shared callsign prediction service."""

from datetime import datetime
import json
import queue
import threading
import tkinter as tk
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText

from output_format import output_record


def _predict(service, tx, rx, hours, at, results):
    # The worker owns no Tk objects. It can finish a bounded network read after
    # the window closes without posting an event to a destroyed Tcl interpreter.
    try:
        records = service.predict(tx, rx, hours, at=at)
    except Exception as exc:
        results.put((None, str(exc)))
    else:
        results.put((records, None))


class PredictionWindow:
    def __init__(self, root, service, hours, at=None, notice=None):
        self.root = root
        self.service = service
        self.records = []
        self.pending = False
        self.closed = False
        self.poll_timer = None
        self.results = queue.Queue(maxsize=1)
        root.title("SondaML · HF propagation")
        root.minsize(620, 560)
        root.geometry("850x720")

        if notice:
            ttk.Label(root, text=notice, padding=(12, 8), wraplength=600).pack(fill="x")

        body = ttk.Frame(root, padding=12)
        body.pack(fill="both", expand=True)
        for column in (0, 1):
            body.columnconfigure(column, weight=1)
        for row in (4, 6):
            body.rowconfigure(row, weight=1)

        self.tx = self._callsign_entry(body, 0, "Transmitter callsign")
        self.rx = self._callsign_entry(body, 1, "Receiver callsign")
        ttk.Label(body, text="Hours").grid(row=0, column=2, sticky="w")
        self.hours = ttk.Combobox(
            body, values=list(range(1, 25)), width=4, state="readonly"
        )
        self.hours.set(str(hours))
        self.hours.grid(row=1, column=2, sticky="w", padx=(0, 8))
        self.submit_button = ttk.Button(body, text="Predict", command=self.submit)
        self.submit_button.grid(row=1, column=3, sticky="e")
        period = ttk.Frame(body)
        period.grid(row=2, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self.when = tk.StringVar(value="Historical" if at is not None else "Now")
        for column, mode in enumerate(("Now", "Historical")):
            ttk.Radiobutton(period, text=mode, variable=self.when, value=mode,
                            command=self.set_period).grid(row=0, column=column, sticky="w")
        ttk.Label(period, text="Date (DD/MM/YYYY)").grid(row=0, column=2, padx=(10, 4))
        self.date = ttk.Entry(period, width=12)
        self.date.grid(row=0, column=3)
        ttk.Label(period, text="Time (UTC, HH:MM)").grid(row=0, column=4, padx=(10, 4))
        self.time = ttk.Entry(period, width=7)
        self.time.grid(row=0, column=5)
        if at is not None:
            self.date.insert(0, at.strftime("%d/%m/%Y"))
            self.time.insert(0, at.strftime("%H:%M"))
        self.set_period()

        self.status = tk.StringVar(value="Enter both callsigns to predict the path.")
        ttk.Label(body, textvariable=self.status, wraplength=540).grid(
            row=3, column=0, columnspan=4, sticky="w", pady=8
        )

        table = ttk.Frame(body)
        table.grid(row=4, column=0, columnspan=4, sticky="nsew")
        columns = (
            ("time", "Time (UTC)", 166), ("band", "Band", 54),
            ("frequency", "MHz", 65), ("snr", "Combined SNR (dB)", 145),
            ("sigma", "Spread (dB)", 105), ("lp", "LP weight", 85),
        )
        self.table = ttk.Treeview(table, columns=[key for key, _, _ in columns],
                                  show="headings", selectmode="browse", height=9)
        for key, title, width in columns:
            self.table.heading(key, text=title)
            self.table.column(key, width=width, minwidth=40, anchor="w")
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.table.pack(side="left", fill="both", expand=True)
        self.table.bind("<<TreeviewSelect>>", self.show_record)

        self.record_info = tk.StringVar(value="Selected prediction")
        ttk.Label(body, textvariable=self.record_info, wraplength=600).grid(
            row=5, column=0, columnspan=4, sticky="w", pady=(10, 4)
        )
        self.detail = ScrolledText(body, height=8, width=40, wrap="word",
                                   font="TkFixedFont", state="disabled")
        self.detail.grid(row=6, column=0, columnspan=4, sticky="nsew")
        self.tx.focus_set()
        root.bind("<Return>", self.submit)
        root.protocol("WM_DELETE_WINDOW", self.close)

    @staticmethod
    def _callsign_entry(parent, column, label):
        ttk.Label(parent, text=label).grid(row=0, column=column, sticky="w")
        entry = ttk.Entry(parent, width=16)
        entry.grid(row=1, column=column, sticky="ew", padx=(0, 8))
        return entry

    def set_period(self):
        state = "normal" if self.when.get() == "Historical" else "disabled"
        for widget in (self.date, self.time):
            widget.configure(state=state)

    def submit(self, event=None):
        if self.pending or self.closed:
            return
        tx, rx = self.tx.get().strip(), self.rx.get().strip()
        if not tx or not rx:
            self.status.set("Enter both transmitter and receiver callsigns.")
            return
        hours = int(self.hours.get())
        at = None
        if self.when.get() == "Historical":
            try:
                at = self.service.parse_at(f"{self.date.get().strip()} {self.time.get().strip()}", hours)
            except ValueError as exc:
                self.status.set(str(exc))
                return
        self.pending = True
        self.submit_button.state(["disabled"])
        self.records = []
        self.table.delete(*self.table.get_children())
        self._set_detail("")
        self.record_info.set("Selected prediction")
        self.status.set(f"Looking up {tx} and {rx} and calculating the path…")
        threading.Thread(
            target=_predict,
            args=(self.service, tx, rx, hours, at, self.results),
            daemon=True,
        ).start()
        self.poll_timer = self.root.after(50, self._poll)

    def _poll(self):
        try:
            records, error = self.results.get_nowait()
        except queue.Empty:
            self.poll_timer = self.root.after(50, self._poll)
            return
        self.poll_timer = None
        self.pending = False
        self.submit_button.state(["!disabled"])
        if error is not None or not records:
            self.status.set(error or "No prediction records were returned.")
            return
        self.records = [output_record(record) for record in records]
        for index, row in enumerate(self.records):
            self.table.insert("", "end", iid=str(index), values=(
                datetime.fromisoformat(row["time_utc"][:16]).strftime("%d/%m/%Y %H:%M"),
                row["band"], row["freq_mhz"],
                row["snr_total_db"], row["sigma_total_db"], f'{row["weight_lp_pct"]}%',
            ))
        tx, rx = records[0]["tx"], records[0]["rx"]
        self.status.set(f'{tx["callsign"]} ({tx["grid"]}) → '
                        f'{rx["callsign"]} ({rx["grid"]}) · {len(records)} predictions')
        self.table.selection_set("0")
        self.table.focus("0")
        self.show_record()

    def _set_detail(self, text):
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        if text:
            self.detail.insert("end", text)
        self.detail.configure(state="disabled")

    def show_record(self, event=None):
        selected = self.table.selection()
        if selected:
            record = self.records[int(selected[0])]
            weather = self.service.fallback_label(record["weather"])
            if not weather:
                weather = "Weather · " + record["weather"]["status"].replace("_", " ")
            revision = record["upstream_revision"]
            self.record_info.set(f"{weather}  ·  Model revision {revision[:12]}")
            self._set_detail(json.dumps(record, indent=2, ensure_ascii=False))

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.poll_timer is not None:
            self.root.after_cancel(self.poll_timer)
        try:
            self.service.close()
        finally:
            self.root.destroy()


def run(service, hours=1, at=None, notice=None):
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        raise RuntimeError(f"Unable to open the desktop window: {exc}") from exc
    window = PredictionWindow(root, service, hours, at, notice)
    try:
        root.mainloop()
    finally:
        window.close()
