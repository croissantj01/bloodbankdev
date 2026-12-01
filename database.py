import os
import sqlite3
from datetime import datetime, date, timedelta

DB_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "bloodbank.db"
)


def get_db_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def add_image_column():
    conn = get_db_connection()
    try:
        columns = conn.execute(
            "PRAGMA table_info(events)"
        ).fetchall()

        if not any(column["name"] == "image" for column in columns):
            conn.execute("ALTER TABLE events ADD COLUMN image TEXT")
            conn.commit()
            print("Added image column to events table.")
        else:
            print("The image column already exists.")
    finally:
        conn.close()

def _fix_old_users_table():

    conn = sqlite3.connect(DB_PATH)
    try:
        columns = conn.execute("PRAGMA table_info(users)").fetchall()
        phone_col = next((c for c in columns if c[1] == "phone_number"), None)

        if phone_col is not None and phone_col[3] == 1:
            print("Fixing old users table (phone_number was NOT NULL)...")
            conn.executescript("""
                BEGIN;
                CREATE TABLE users_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    full_name TEXT,
                    email TEXT UNIQUE NOT NULL,
                    phone_number TEXT UNIQUE,
                    hashed_password TEXT NOT NULL,
                    role TEXT NOT NULL
                );
                INSERT INTO users_new (id, full_name, email, phone_number, hashed_password, role)
                    SELECT id, full_name, email, phone_number, hashed_password, role FROM users;
                DROP TABLE users;
                ALTER TABLE users_new RENAME TO users;
                COMMIT;
            """)
    finally:
        conn.close()


def _upgrade_appointments_table():

    conn = sqlite3.connect(DB_PATH)
    try:
        cols = {c[1] for c in conn.execute("PRAGMA table_info(appointments)").fetchall()}

        if "event_id" not in cols:
            conn.execute("""ALTER TABLE appointments
                            ADD COLUMN event_id INTEGER
                            REFERENCES events(event_id) ON DELETE SET NULL""")
        if "appointment_time" not in cols:
            conn.execute("ALTER TABLE appointments ADD COLUMN appointment_time TEXT")
        if "notes" not in cols:
            conn.execute("ALTER TABLE appointments ADD COLUMN notes TEXT")

        # UPDATED: Include appointment_date so a donor can book the same event on different days
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ux_appt_donor_event_date
                        ON appointments(donor_id, event_id, appointment_date)
                        WHERE status != 'Cancelled' AND event_id IS NOT NULL""")
        conn.commit()
    finally:
        conn.close()


def _migrate_announcements(conn):
    """
    SQLite table names are case-insensitive, so an old 'Announcements' table
    (details / date / user_id) silently blocked the real 'announcements' table
    (category / message / image_filename / status) from ever being created.
    An empty old table is dropped; one holding rows is renamed, not lost.
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(announcements)").fetchall()}
    if cols and "category" not in cols:
        rows = conn.execute("SELECT COUNT(*) FROM announcements").fetchone()[0]
        if rows == 0:
            conn.execute("DROP TABLE announcements")
        else:
            conn.execute("ALTER TABLE announcements RENAME TO announcements_old")
            print("Old announcements table kept as announcements_old")


def _add_missing_columns():
    """CREATE TABLE IF NOT EXISTS never adds columns to an existing table."""
    wanted = {
        "users": {
            "status": "TEXT NOT NULL DEFAULT 'Active'",
            "organisation": "TEXT",
            "created_at": "TEXT",
            "must_change_password": "INTEGER NOT NULL DEFAULT 0",
        },
        "blood_requests": {"reason": "TEXT"},
        # when a unit left stock (issued, used or expired) and which request it went to
        "donations": {"status_changed_at": "TEXT", "request_id": "INTEGER"},
    }
    conn = sqlite3.connect(DB_PATH)
    try:
        for table, columns in wanted.items():
            have = {c[1] for c in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for name, definition in columns.items():
                if name not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                    print(f"Added missing column: {table}.{name}")
        conn.commit()
    finally:
        conn.close()


def init_db():
    conn = get_db_connection()

    conn.execute('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT,
            email TEXT UNIQUE NOT NULL,
            organisation TEXT,
            phone_number TEXT UNIQUE,
            hashed_password TEXT NOT NULL,
            role TEXT NOT NULL
        )
    ''')

    conn.execute("""
                CREATE TABLE IF NOT EXISTS Admin (
                    admin_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL UNIQUE,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                )
            """)

    conn.execute('''
        CREATE TABLE IF NOT EXISTS donors (
            donor_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL UNIQUE,
            donor_name TEXT,
            ic TEXT NOT NULL UNIQUE,
            blood_type TEXT NOT NULL,
            dob TEXT NOT NULL,
            address TEXT NOT NULL,
            gender TEXT NOT NULL,
            emergency_contact TEXT NOT NULL,
            weight FLOAT NOT NULL,
            height FLOAT NOT NULL,

            FOREIGN KEY (user_id)
                REFERENCES users(id)
                ON DELETE CASCADE
        )
    ''')
    # Add missing columns to an existing donors table
    # Add missing columns to an existing donors table
    donor_columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(donors)").fetchall()
    }

    missing_donor_columns = {
        "donor_name": "TEXT",
        "weight": "FLOAT",
        "height": "FLOAT",
    }

    for column_name, column_type in missing_donor_columns.items():
        if column_name not in donor_columns:
            conn.execute(
                f"ALTER TABLE donors ADD COLUMN {column_name} {column_type}"
            )
            print(f"Added missing column: {column_name}")

    conn.execute('''
        CREATE TABLE IF NOT EXISTS appointments (
            appointment_id INTEGER PRIMARY KEY AUTOINCREMENT,
            donor_id INTEGER NOT NULL,
            event_id INTEGER,
            appointment_date DATE NOT NULL,
            appointment_time TEXT,
            status TEXT NOT NULL,
            notes TEXT,

            FOREIGN KEY (donor_id)
                REFERENCES donors(donor_id)
                ON DELETE CASCADE,
            FOREIGN KEY (event_id)
                REFERENCES events(event_id)
                ON DELETE SET NULL
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS donations (
            donation_id INTEGER PRIMARY KEY AUTOINCREMENT,
            donor_id INTEGER NOT NULL,
            collection_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expiry_date DATE NOT NULL,
            blood_group TEXT NOT NULL,
            volume_blood FLOAT NOT NULL,
            status TEXT NOT NULL,
            status_changed_at TEXT,
            request_id INTEGER,

            FOREIGN KEY (donor_id)
                REFERENCES donors(donor_id)
                ON DELETE CASCADE
        )
    ''')


    conn.execute('''
        CREATE TABLE IF NOT EXISTS blood_requests (
            request_id INTEGER PRIMARY KEY AUTOINCREMENT,
            hospital_name TEXT NOT NULL,
            staff_id INTEGER NOT NULL,
            blood_group TEXT NOT NULL,
            units_requested INTEGER NOT NULL,
            reason TEXT,
            status TEXT DEFAULT 'Pending',
            request_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

            FOREIGN KEY (staff_id)
                REFERENCES users(id)
                ON DELETE CASCADE
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            event_date DATE NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            place TEXT NOT NULL,
            address TEXT NOT NULL,
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    _migrate_announcements(conn)

    conn.execute('''
        CREATE TABLE IF NOT EXISTS announcements (
            announcement_id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            category TEXT NOT NULL,
            message TEXT NOT NULL,
            image_filename TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            status TEXT NOT NULL DEFAULT 'Published'
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS rewards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            desc TEXT,
            points INTEGER NOT NULL,
            stock INTEGER,
            status TEXT DEFAULT 'Active',
            needs_phone INTEGER DEFAULT 0,
            created_at TEXT
        )
    ''')

    conn.execute('''
            CREATE TABLE IF NOT EXISTS reward_claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                reward_id INTEGER,
                reward TEXT,
                phone TEXT,
                points INTEGER,
                created_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users(id),
                FOREIGN KEY (reward_id) REFERENCES rewards(id)
            )
        ''')

    conn.execute('''
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                is_read INTEGER DEFAULT 0,
                created_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users(id)
            )
        ''')

    # One row each time a blood type drops to Low or Critical
    conn.execute('''
            CREATE TABLE IF NOT EXISTS stock_alerts (
                alert_id INTEGER PRIMARY KEY AUTOINCREMENT,
                blood_group TEXT NOT NULL,
                level TEXT NOT NULL,
                units INTEGER NOT NULL,
                staff_notified INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                resolved_at TEXT
            )
        ''')

    # Announcements a donor chose to hide from their own feed
    conn.execute('''
            CREATE TABLE IF NOT EXISTS hidden_announcements (
                user_id INTEGER NOT NULL,
                announcement_id INTEGER NOT NULL,
                hidden_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, announcement_id),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (announcement_id)
                    REFERENCES announcements(announcement_id) ON DELETE CASCADE
            )
        ''')

    today_str = date.today().isoformat()
    conn.execute('''
            INSERT INTO events (event_id, title, event_date, start_time, end_time, place, address, notes)
            SELECT 1, 'Main Donation Centre', ?, '08:00', '17:00', 'Main Blood Centre HQ', '123 Central Health Avenue', 'Permanent Walk-in & Appointment Blood Donation Centre'
            WHERE NOT EXISTS (SELECT 1 FROM events WHERE event_id = 1 OR title = 'Main Donation Centre');
        ''', (today_str,))

    conn.commit()

    _upgrade_rewards_table(conn)

    conn.close()
    add_image_column()


    # Repair a leftover old users table, if there is one
    _fix_old_users_table()
    _upgrade_appointments_table()
    _add_missing_columns()

    print("Database ready:", DB_PATH)


# ---------------------------------------------------------------
# Blood stock (shared by the app and the sample data)
# ---------------------------------------------------------------
BLOOD_TYPES = ["A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"]
MIN_THRESHOLD = 20              # units per blood type
DONATION_INTERVAL_DAYS = 84     # 12 weeks between whole-blood donations


def stock_level(units):
    """Critical at half the minimum or less, Low below the minimum."""
    if units <= MIN_THRESHOLD * 0.5:
        return 'Critical'
    if units < MIN_THRESHOLD:
        return 'Low'
    return 'Sufficient'


def stock_as_of(conn, day):
    """{blood_group: units} on the shelf at the end of `day` (YYYY-MM-DD).
    A unit counts when it had been collected by then, had not expired, and had
    not yet left stock (issued to a hospital, used or expired)."""
    rows = conn.execute("""
        SELECT blood_group, COUNT(*) AS units FROM donations
        WHERE date(collection_date) <= date(:day)
          AND date(expiry_date) >= date(:day)
          AND (status = 'Available'
               OR date(COALESCE(status_changed_at,
                                CASE WHEN status = 'Expired'
                                     THEN date(expiry_date, '+1 day') END)) > date(:day))
        GROUP BY blood_group""", {"day": day}).fetchall()
    return {r["blood_group"]: r["units"] for r in rows}


def refresh_stock_alerts(conn, day, now):
    """Bring stock alerts up to date for `day` (the caller commits):
    units past their expiry date are marked Expired; a blood type that drops to
    Low, or from Low to Critical, raises an alert and notifies every active
    blood bank staff member; an alert closes once that type is Sufficient again.
    Returns the new alerts as (blood_group, level, units)."""
    conn.execute("""
        UPDATE donations
           SET status = 'Expired',
               status_changed_at = date(expiry_date, '+1 day') || ' 00:00:00'
         WHERE status = 'Available' AND date(expiry_date) < date(?)""", (day,))

    stock = stock_as_of(conn, day)
    staff = [r["id"] for r in conn.execute(
        "SELECT id FROM users WHERE role = 'blood_bank_staff' "
        "AND COALESCE(status, 'Active') != 'Inactive'")]
    new_alerts = []
    for blood in BLOOD_TYPES:
        units = stock.get(blood, 0)
        level = stock_level(units)
        open_alert = conn.execute(
            "SELECT alert_id, level FROM stock_alerts WHERE blood_group = ? AND resolved_at IS NULL "
            "ORDER BY alert_id DESC LIMIT 1", (blood,)).fetchone()

        if level == 'Sufficient':
            if open_alert:
                conn.execute("UPDATE stock_alerts SET resolved_at = ? WHERE alert_id = ?",
                             (now, open_alert["alert_id"]))
            continue
        if open_alert and not (open_alert["level"] == 'Low' and level == 'Critical'):
            continue                                    # already alerted for this drop
        if open_alert:                                  # Low got worse: replace with Critical
            conn.execute("UPDATE stock_alerts SET resolved_at = ? WHERE alert_id = ?",
                         (now, open_alert["alert_id"]))

        conn.execute("""INSERT INTO stock_alerts (blood_group, level, units, staff_notified, created_at)
                        VALUES (?, ?, ?, ?, ?)""", (blood, level, units, len(staff), now))
        for uid in staff:
            conn.execute("""INSERT INTO notifications (user_id, title, message, created_at)
                            VALUES (?, ?, ?, ?)""",
                         (uid, "Low Stock Alert",
                          f"{blood} stock is {level.lower()}: {units} unit(s) left "
                          f"(minimum {MIN_THRESHOLD}).", now))
        new_alerts.append((blood, level, units))
    return new_alerts


def get_user_by_email(email):
    email = (email or "").strip().lower()
    conn = get_db_connection()
    try:
        return conn.execute(
            "SELECT * FROM users WHERE email = ?", (email,)
        ).fetchone()
    finally:
        conn.close()

def _upgrade_rewards_table(conn):
    """Ensure rewards and reward_claims tables have the latest columns."""
    for table, column, ddl in (("rewards", "needs_phone", "INTEGER NOT NULL DEFAULT 0"),
                               ("reward_claims", "phone", "TEXT")):
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            print(f"Added missing column: {table}.{column}")
    conn.commit()

    # Older databases created rewards.stock as NOT NULL, which made
    # "unlimited stock" (a blank stock box) impossible to save.
    stock_col = next((r for r in conn.execute("PRAGMA table_info(rewards)").fetchall()
                      if r["name"] == "stock"), None)
    if stock_col is not None and stock_col["notnull"]:
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            conn.execute("BEGIN")
            conn.execute('''
                CREATE TABLE rewards_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    desc TEXT,
                    points INTEGER NOT NULL,
                    stock INTEGER,
                    status TEXT DEFAULT 'Active',
                    needs_phone INTEGER DEFAULT 0,
                    created_at TEXT
                )
            ''')
            conn.execute('''
                INSERT INTO rewards_new (id, name, desc, points, stock, status, needs_phone, created_at)
                SELECT id, name, desc, points, stock, status, needs_phone, created_at FROM rewards
            ''')
            conn.execute("DROP TABLE rewards")
            conn.execute("ALTER TABLE rewards_new RENAME TO rewards")
            conn.commit()
            print("Upgraded rewards table: stock can now be blank (unlimited).")
        except sqlite3.Error:
            conn.rollback()
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON")


# ---------------------------------------------------------------
# Events (blood donation events managed by the admin)
# ---------------------------------------------------------------
def get_all_events():
    """Every event as a dict shaped for the Manage Events page."""
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT
                event_id AS id,
                title,
                event_date AS "date",
                start_time AS "start",
                end_time AS "end",
                place,
                address,
                COALESCE(notes, '') AS notes,
                image,
                (SELECT COUNT(*) FROM appointments a
                  WHERE a.event_id = events.event_id
                    AND a.status = 'Booked') AS booked_count
            FROM events
            ORDER BY event_date, start_time
            """
        ).fetchall()

        return [dict(r) for r in rows]
    finally:
        conn.close()


def add_event(title, event_date, start_time, end_time,
              place, address, notes, image=None):
    conn = get_db_connection()
    try:
        conn.execute(
            """INSERT INTO events
                   (title, event_date, start_time, end_time,
                    place, address, notes, image)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (title, event_date, start_time, end_time,
             place, address, notes or None, image),
        )
        conn.commit()
    finally:
        conn.close()

def update_event(
    event_id, title, event_date, start_time, end_time,
    place, address, notes, image=None
):
    """
    Returns True if updated, False if the event doesn't exist.
    Raises ValueError if donors have booked and the date, time or
    location would change.
    """
    conn = get_db_connection()
    try:
        old = conn.execute(
            "SELECT * FROM events WHERE event_id = ?", (event_id,)
        ).fetchone()
        if old is None:
            return False

        booked = conn.execute(
            """SELECT COUNT(*) FROM appointments
                WHERE event_id = ? AND status = 'Booked'""",
            (event_id,),
        ).fetchone()[0]

        if booked:
            before = (old["event_date"], old["start_time"], old["end_time"],
                      old["place"], old["address"])
            after = (event_date, start_time, end_time, place, address)
            if before != after:
                raise ValueError(
                    f"{booked} donor(s) have booked this event, so the date, "
                    "time and location can't be changed. You can still edit "
                    "the name, notes and image."
                )

        if image:
            conn.execute(
                """UPDATE events
                      SET title = ?, event_date = ?, start_time = ?,
                          end_time = ?, place = ?, address = ?, notes = ?,
                          image = ?
                    WHERE event_id = ?""",
                (title, event_date, start_time, end_time,
                 place, address, notes or None, image, event_id),
            )
        else:
            conn.execute(
                """UPDATE events
                      SET title = ?, event_date = ?, start_time = ?,
                          end_time = ?, place = ?, address = ?, notes = ?
                    WHERE event_id = ?""",
                (title, event_date, start_time, end_time,
                 place, address, notes or None, event_id),
            )

        conn.commit()
        return True
    finally:
        conn.close()


def delete_event(event_id):
    """Returns True if an event was deleted, False if the id does not exist."""
    conn = get_db_connection()
    try:
        # Donors who booked this event keep a record, marked as cancelled
        conn.execute("UPDATE appointments SET status = 'Cancelled' "
                     "WHERE event_id = ? AND status = 'Booked'", (event_id,))
        cur = conn.execute("DELETE FROM events WHERE event_id = ?", (event_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ---------------------------------------------------------------
# Donor appointments (donors book a time at an admin-created event)
# ---------------------------------------------------------------
SLOT_MINUTES  = 30   # length of one appointment time
SLOT_CAPACITY = 5    # donors allowed per time slot


def _time_label(hhmm):
    """'14:30' -> '2:30 PM'"""
    return datetime.strptime(hhmm, "%H:%M").strftime("%I:%M %p").lstrip("0")


def _make_slots(start, end):
    cur  = datetime.strptime(start, "%H:%M")
    last = datetime.strptime(end, "%H:%M")
    step = timedelta(minutes=SLOT_MINUTES)
    slots = []
    while cur + step <= last:
        slots.append(cur.strftime("%H:%M"))
        cur += step
    return slots


def get_donor_by_email(email):
    """The donors row for this login email, or None if not registered as a donor."""
    email = (email or "").strip().lower()
    conn = get_db_connection()
    try:
        row = conn.execute(
            """SELECT d.donor_id, d.user_id, d.donor_name, d.blood_type
                 FROM donors d JOIN users u ON d.user_id = u.id
                WHERE u.email = ?""", (email,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_bookable_events(donor_id=None):
    now = datetime.now()
    today = now.date().isoformat()
    conn = get_db_connection()
    try:
        events = conn.execute(
            "SELECT * FROM events WHERE event_date >= ? OR title = 'Main Donation Centre' ORDER BY event_date, start_time",
            (today,)).fetchall()

        taken = {}
        for r in conn.execute(
                """SELECT event_id, appointment_date, appointment_time, COUNT(*) AS n
                     FROM appointments
                    WHERE event_id IS NOT NULL AND status != 'Cancelled'
                    GROUP BY event_id, appointment_date, appointment_time"""):
            taken[(r["event_id"], r["appointment_date"], r["appointment_time"])] = r["n"]

        result = []
        for e in events:
            is_main = (e["title"] == 'Main Donation Centre')
            ev_date = datetime.strptime(e["event_date"], "%Y-%m-%d").date()

            base_slots = _make_slots(e["start_time"], e["end_time"])
            slots = []

            for s in base_slots:
                # For regular events today, filter out past times. Main centre allows all future/today times.
                if not is_main and ev_date == now.date() and s <= now.strftime("%H:%M"):
                    continue

                # For main centre, check availability based on today as a default preview or let the modal handle date selection
                check_date = today if is_main else e["event_date"]
                left = SLOT_CAPACITY - taken.get((e["event_id"], check_date, s), 0)
                slots.append({"time": s, "label": _time_label(s), "available": max(left, 0)})

            result.append({
                "id": e["event_id"],
                "name": e["title"],
                "location": e["place"],
                "address": e["address"],
                "event_date": e["event_date"],
                "start_time": _time_label(e["start_time"]),
                "end_time": _time_label(e["end_time"]),
                "description": e["notes"] or "",
                "image": e["image"],
                "is_permanent": is_main,
                "available_times": slots,
                "base_slots": base_slots,
            })
        return result
    finally:
        conn.close()

def _parse_dt(value):
    """'2026-10-24 09:30:00' or '2026-10-24' -> (datetime or None, has_time)"""
    if not value:
        return None, False
    text = str(value).strip()
    for fmt, has_time in (("%Y-%m-%d %H:%M:%S", True),
                          ("%Y-%m-%d %H:%M", True),
                          ("%Y-%m-%d", False)):
        try:
            return datetime.strptime(text, fmt), has_time
        except ValueError:
            continue
    return None, False


def get_donation_history(donor_id):
    """Everything the donation_history.html page needs for one donor."""
    conn = get_db_connection()
    try:
        donor = conn.execute(
            "SELECT blood_type FROM donors WHERE donor_id = ?", (donor_id,)
        ).fetchone()
        donor_group = donor["blood_type"] if donor else "—"

        donation_rows = conn.execute(
            """SELECT donation_id, collection_date, blood_group, volume_blood
                 FROM donations
                WHERE donor_id = ?""",
            (donor_id,),
        ).fetchall()

        cancelled_rows = conn.execute(
            """SELECT a.appointment_id, a.appointment_date,
                      a.appointment_time, a.notes, e.title
                 FROM appointments a
                 LEFT JOIN events e ON a.event_id = e.event_id
                WHERE a.donor_id = ? AND a.status = 'Cancelled'""",
            (donor_id,),
        ).fetchall()
    finally:
        conn.close()

    entries = []          # (sort_key, record)
    donation_dates = []

    # ---- completed donations ----
    for r in donation_rows:
        dt, has_time = _parse_dt(r["collection_date"])
        if dt is None:
            continue
        donation_dates.append(dt)

        volume = r["volume_blood"]
        volume_text = f"{volume:g} ml" if volume is not None else "—"

        entries.append((dt, {
            "status": "completed",
            "date": dt.strftime("%d %b %Y"),
            "date_iso": dt.strftime("%Y-%m-%d"),
            "time": dt.strftime("%I:%M %p").lstrip("0") if has_time else "",
            "title": "Blood Donation",
            "blood_group": r["blood_group"],
            "volume": volume_text,
            "notes": "",
        }))

    # ---- cancelled appointments ----
    for r in cancelled_rows:
        dt, _ = _parse_dt(r["appointment_date"])
        if dt is None:
            continue

        time_label = ""
        if r["appointment_time"]:
            try:
                time_label = _time_label(r["appointment_time"])
                dt = datetime.strptime(
                    f'{r["appointment_date"]} {r["appointment_time"]}',
                    "%Y-%m-%d %H:%M",
                )
            except ValueError:
                pass

        entries.append((dt, {
            "status": "cancelled",
            "date": dt.strftime("%d %b %Y"),
            "date_iso": dt.strftime("%Y-%m-%d"),
            "time": time_label,
            "title": r["title"] or "Blood donation event",
            "blood_group": donor_group,
            "volume": "—",
            "notes": r["notes"] or "",
        }))

    entries.sort(key=lambda item: item[0], reverse=True)   # newest first
    records = [rec for _, rec in entries]

    donation_dates.sort(reverse=True)
    this_year = date.today().year
    last = donation_dates[0] if donation_dates else None

    return {
        "records": records,
        "total_donations": len(donation_dates),
        "year_donations": sum(1 for d in donation_dates if d.year == this_year),
        "current_year": this_year,
        "last_donation_day": last.strftime("%d %b") if last else "—",
        "last_donation_year": str(last.year) if last else "No donations yet",
    }

def get_user_details(user_id):
    """Full profile for the Manage Users 'View' popup (donor or staff)."""
    conn = get_db_connection()
    try:
        u = conn.execute(
            """SELECT u.id, u.full_name, u.email, u.phone_number, u.role,
                      u.status, u.organisation, u.created_at,
                      d.donor_id, d.donor_name, d.ic, d.blood_type, d.dob,
                      d.address, d.gender, d.emergency_contact,
                      d.weight, d.height
                 FROM users u
                 LEFT JOIN donors d ON d.user_id = u.id
                WHERE u.id = ?""",
            (user_id,),
        ).fetchone()
        if u is None:
            return None

        donation_count, last_donation, upcoming = 0, None, 0
        if u["donor_id"]:
            donation_count = conn.execute(
                "SELECT COUNT(*) FROM donations WHERE donor_id = ?",
                (u["donor_id"],),
            ).fetchone()[0]
            last_donation = conn.execute(
                "SELECT MAX(collection_date) FROM donations WHERE donor_id = ?",
                (u["donor_id"],),
            ).fetchone()[0]
            upcoming = conn.execute(
                """SELECT COUNT(*) FROM appointments
                    WHERE donor_id = ? AND status = 'Booked'
                      AND appointment_date >= ?""",
                (u["donor_id"], date.today().isoformat()),
            ).fetchone()[0]
    finally:
        conn.close()

    def fmt(value):
        if not value:
            return ""
        text = str(value)[:10]
        try:
            return datetime.strptime(text, "%Y-%m-%d").strftime("%d %b %Y")
        except ValueError:
            return str(value)

    age = ""
    if u["dob"]:
        try:
            born = datetime.strptime(u["dob"], "%Y-%m-%d").date()
            today = date.today()
            age = today.year - born.year - (
                (today.month, today.day) < (born.month, born.day))
        except ValueError:
            pass

    is_donor = (u["role"] or "").strip().lower() == "donor"
    weight = u["weight"] if u["weight"] else None
    height = u["height"] if u["height"] else None

    return {
        "id": u["id"],
        "is_donor": is_donor,
        "registered": bool(u["donor_id"]),
        "name": u["donor_name"] or u["full_name"] or "",
        "email": u["email"] or "",
        "phone": u["phone_number"] or "",
                "role": (u["role"] or "").title(),
        "status": u["status"],
        "organisation": u["organisation"] or "",
        "created": fmt(u["created_at"]),
        "ic": u["ic"] or "",
        "dob": fmt(u["dob"]),
        "age": age,
        "gender": u["gender"] or "",
        "blood_type": u["blood_type"] or "",
        "address": u["address"] or "",
        "emergency_contact": u["emergency_contact"] or "",
        "weight": f"{weight:g} kg" if weight else "",
        "height": f"{height:g} cm" if height else "",
        "donation_count": donation_count,
        "last_donation": fmt(last_donation),
        "upcoming": upcoming,
    }

def create_appointment(donor_id, event_id, appointment_date, appt_time, notes=""):
    """
    Book a time slot for a specific user-selected date. Returns (True, message) or (False, reason).
    """
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")   # lock so two donors cannot take the last place

        ev = conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
        if not ev:
            return False, "That event no longer exists."

        now = datetime.now()
        try:
            appt_dt = datetime.strptime(appointment_date, "%Y-%m-%d").date()
        except ValueError:
            return False, "Invalid appointment date format."

        if appt_dt < now.date():
            return False, "You cannot book an appointment for a past date."

        is_main = ev["title"] == 'Main Donation Centre'
        if not is_main and appointment_date != ev["event_date"]:
            return False, "Please book on the day of the event."
        if is_main and (appt_dt - now.date()).days > 90:
            return False, "Appointments can be booked up to 90 days ahead."

        # Only one upcoming appointment at a time
        upcoming = conn.execute(
            """SELECT appointment_date FROM appointments
                WHERE donor_id = ? AND status = 'Booked' AND appointment_date >= ?
                ORDER BY appointment_date LIMIT 1""",
            (donor_id, now.date().isoformat())).fetchone()
        if upcoming:
            return False, ("You already have an appointment on %s. Cancel it first to book a "
                           "different one." % datetime.strptime(upcoming["appointment_date"],
                                                                  "%Y-%m-%d").strftime("%d %b %Y"))

        # Whole-blood donors need 12 weeks between donations
        last = conn.execute(
            "SELECT MAX(date(collection_date)) FROM donations WHERE donor_id = ?",
            (donor_id,)).fetchone()[0]
        if last:
            next_ok = datetime.strptime(last, "%Y-%m-%d").date() + timedelta(days=DONATION_INTERVAL_DAYS)
            if appt_dt < next_ok:
                return False, ("Your last donation was on %s. You can donate again from %s."
                               % (datetime.strptime(last, "%Y-%m-%d").strftime("%d %b %Y"),
                                  next_ok.strftime("%d %b %Y")))

        if appt_time not in _make_slots(ev["start_time"], ev["end_time"]):
            return False, "Please choose one of the available times."
        if appt_dt == now.date() and appt_time <= now.strftime("%H:%M"):
            return False, "That time has already passed."

        # Check if already booked for this event on this specific date
        already = conn.execute(
            """SELECT 1 FROM appointments
                WHERE donor_id = ? AND event_id = ? AND appointment_date = ? AND status != 'Cancelled'""",
            (donor_id, event_id, appointment_date)).fetchone()
        if already:
            return False, "You have already booked an appointment for this date."

        # Check capacity for this specific date and time slot
        used = conn.execute(
            """SELECT COUNT(*) FROM appointments
                WHERE event_id = ? AND appointment_date = ? AND appointment_time = ? AND status != 'Cancelled'""",
            (event_id, appointment_date, appt_time)).fetchone()[0]
        if used >= SLOT_CAPACITY:
            return False, "Sorry, that time slot is full for the selected date. Please pick another time."

        conn.execute(
            """INSERT INTO appointments
                   (donor_id, event_id, appointment_date, appointment_time, status, notes)
               VALUES (?, ?, ?, ?, 'Booked', ?)""",
            (donor_id, event_id, appointment_date, appt_time, notes or None))
        conn.commit()

        return True, "Appointment confirmed: %s on %s at %s." % (
            ev["title"], appt_dt.strftime("%d %b %Y"), _time_label(appt_time))

    except sqlite3.IntegrityError:
        return False, "You have already booked an appointment on this date."
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()


def get_donor_upcoming_appointments(donor_id):
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """SELECT a.appointment_id, a.appointment_date, a.appointment_time,
                      e.title, e.place
                 FROM appointments a
                 LEFT JOIN events e ON a.event_id = e.event_id
                WHERE a.donor_id = ? AND a.status = 'Booked'
                  AND a.appointment_date >= ?
                ORDER BY a.appointment_date, a.appointment_time""",
            (donor_id, date.today().isoformat())).fetchall()

        return [{
            "appointment_id": r["appointment_id"],
            "appointment_date": datetime.strptime(r["appointment_date"], "%Y-%m-%d").date(),
            "time_label": _time_label(r["appointment_time"]) if r["appointment_time"] else "",
            "title": r["title"],
            "place": r["place"],
        } for r in rows]
    finally:
        conn.close()


def cancel_donor_appointment(appointment_id, donor_id):
    """A donor can only cancel their own upcoming booked appointment."""
    conn = get_db_connection()
    try:
        cur = conn.execute(
            """UPDATE appointments SET status = 'Cancelled'
                WHERE appointment_id = ? AND donor_id = ?
                  AND status = 'Booked' AND appointment_date >= ?""",
            (appointment_id, donor_id, date.today().isoformat()))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()