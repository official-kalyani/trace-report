# Cyber Exper Django Starter (SQLite)

## What is included
A working Django baseline with SQLite settings, login, responsive navigation, admin, Excel/CSV import, record search/detail, PIN mapping, District and Police Station profiles, scoped case access, recovery reporting, and basic district reports.

## Setup (Windows CMD)
1. Extract ZIP.
2. Copy `.env.example` to `.env` and set a strong SECRET_KEY. SQLite stores data in `db.sqlite3` by default.
3. From the project folder:
   ```
   py -m pip install -r requirements.txt
   py manage.py makemigrations core
   py manage.py migrate
   py manage.py createsuperuser
   ```
5. Start: `py manage.py runserver`

## Demo data
The seed SQL inserts fictional users with unusable passwords (`!`) and synthetic PIN mappings. Set passwords from Django admin or use `changepassword`. Synthetic PINs are NOT valid/verified postal routing data. Replace with authoritative India Post data before operational use.

## Excel format
Required headers: Request ID and IMEI. Optional columns: Reporting Num, Brand, Model, Num used after lost, Alternate Number, Latest Access after lost, Name, Address, PIN Code, Police Station. Supports XLSX/XLS/CSV; maximum upload 50 MB.
XLS imports use `xlrd`. Invalid non-empty PIN codes, unknown police stations, and invalid provided timestamps are rejected per row. Police station names are matched within a verified PIN's active district.

## Roles and tracking
Administrators can import and manage master data. User profiles include an optional email ID. District accounts can view all records mapped to their selected district. Police Station accounts can view records mapped to their selected active station. Both can report a recovery from an authorized record detail page; recovery date and remarks are recorded. Viewers have read-only access. Historical records need a Police Station selected before they appear to station accounts.

Administrators can permanently delete individual records or all records from the Records page. Deletion requires confirmation and is audit-logged; related recovery history and assignments are deleted with their record.

Superusers can create and manage announcements in **Admin → Announcements**. Active announcements appear in a continuously repeating ticker below the dashboard heading; inactive announcements remain stored but are hidden.

Superusers can add PIN codes inline when creating or editing a district, or use **Districts → Upload PIN codes from Excel**. The workbook must have `State`, `District`, and `Pincode` columns, with one PIN code per row; the uploader can also download a sample workbook. New district/PIN mappings are stored as unverified and must be reviewed in the PIN Code admin before they are used for record mapping. Format the Pincode column as text to preserve leading zeroes.

## Important limitations
This is a runnable starter implementation, not a certified production system. Add review/approval workflow, stronger audit coverage, rate limiting, secure private media storage, export controls, and tests before deployment. Do not use demo records or synthetic PINs for real cases.
