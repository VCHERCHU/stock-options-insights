# Yam Mooncake Group Order — Lovable prompt

A ready-to-paste prompt set for building a group-order web app for yam mooncakes from
**Wang Wang Crispy Curry Puff**.

**How to use it**

1. Create a new project at [lovable.dev](https://lovable.dev).
2. Paste **Section 1** verbatim as your first message. Let Lovable connect Supabase when it
   offers — the app needs it for shared storage.
3. Once the first build works, iterate with the one-liners in **Section 2**.
4. Publish and drop the URL in your group chat.

**Two things baked into this design, so you are not surprised:**

- There is **no login**. Anyone with the link can add, edit or delete any order — including
  someone else's. That is deliberate: it is what lets you fix a colleague's typo without an
  admin account. Fine inside a trusted team; Section 2 has a passphrase gate if you want one.
- Price is **per piece, regardless of box size**. A box of 4 double-yolk is 4 × $11.50 = $46.
  Box size only tells the shop how to pack. Section 2 has a fix if Wang Wang discounts boxes.

---

## Section 1 — Main prompt

> Paste everything in the block below as your first Lovable message.

```text
Build an internal group-order web app called "Yam Mooncake Group Order" for consolidating
colleagues' orders of yam mooncakes from Wang Wang Crispy Curry Puff. Colleagues open a
shared link, enter their name and their mooncake order. The organiser then exports one
consolidated order to send to the shop.

## ACCESS MODEL
- No authentication, no accounts, no sign-up. It is a public link shared inside one office.
- People identify themselves by typing their name into the form.
- Everyone can see everyone else's orders, and anyone can edit or delete any order. This is
  intentional for a small trusted group — do not add a login screen.

## PRODUCT AND PRICING
Three mooncake types, priced per piece:

| Type         | Price per piece |
|--------------|-----------------|
| No Yolk      | $9.50           |
| Single Yolk  | $10.50          |
| Double Yolk  | $11.50          |

Mooncakes are sold in boxes of 1, 2 or 4 pieces. A box holds one type only.
Price does NOT change with box size — box size only determines how the shop packs the order.

Arithmetic, applied everywhere:
- pieces = box_size x box_count
- line_total = pieces x unit_price_for_type
Show all money as SGD with two decimals (e.g. $95.00) and use tabular/monospaced numerals so
columns of figures line up.

Keep the three prices and the three box sizes in ONE config constant file (e.g.
src/config/pricing.ts) so they can be changed in one place. Do not store prices in the
database.

## DATA MODEL (Supabase)
Table `orders`
- id            uuid primary key default gen_random_uuid()
- person_name   text not null
- notes         text
- created_at    timestamptz not null default now()
- updated_at    timestamptz not null default now()

Table `order_items`
- id            uuid primary key default gen_random_uuid()
- order_id      uuid not null references orders(id) on delete cascade
- mooncake_type text not null check (mooncake_type in ('no_yolk','single_yolk','double_yolk'))
- box_size      integer not null check (box_size in (1,2,4))
- box_count     integer not null check (box_count between 1 and 50)

One `orders` row per person, with one or more `order_items` rows. Enable RLS on both tables
and add permissive policies allowing the anon role to select, insert, update and delete. This
app is unauthenticated by design, so anon needs full access — do not gate it behind auth.

## PAGE 1 — "/" (Order page)
Top to bottom:
1. Festive hero header: title "Yam Mooncake Group Order", subtitle "Wang Wang Crispy Curry
   Puff", and a moon motif.
2. Three price cards, one per type, showing the name and price per piece.
3. Order form:
   - "Your name" text input (required).
   - Repeatable order line rows. Each row: mooncake type (select), box size (select: Box of
     1 / Box of 2 / Box of 4), number of boxes (number input, min 1 max 50), and a computed
     read-only "= N pcs, $X.XX" for that row, plus a remove-row button.
   - "+ Add another line" button. Start with one empty row.
   - "Notes / special requests" textarea (optional, e.g. "collecting Friday").
   - A live running total above the submit button: total pieces and total dollars for THIS
     person's order, recalculating as they type.
   - "Submit order" button. Validation: name required, at least one line with a box count of
     1 or more. Show inline field errors, not just a toast.
   - If the typed name matches an existing order (case-insensitive, trimmed), warn before
     submitting: "Someone named <name> has already ordered — edit that order instead?" with
     buttons "Edit existing order" and "Add as a separate order".
4. Sticky summary strip (bottom on mobile, top of the table on desktop) with three figures:
   total pieces ordered, total dollars, number of people who have ordered.
5. Shared orders table, visible to everyone, one row per person:
   columns = Name | Order (e.g. "Double Yolk: 1x box of 4, 1x box of 2") | Pieces | Total |
   Notes | actions (Edit, Delete).
   - Edit loads that order back into the form (scroll to it) and switches the button to
     "Update order", with a "Cancel edit" escape.
   - Delete opens a confirmation dialog naming the person before deleting.
   - Sort by created_at ascending. Show a friendly empty state when there are no orders yet:
     "No orders yet — be the first!"
6. A prominent link/button to "/summary" labelled "View consolidated order".

Show a toast on successful submit, update and delete. Refetch data after every mutation so
totals stay correct for everyone.

## PAGE 2 — "/summary" (Consolidated order)
This is the sheet the organiser sends to the shop.
1. "Order for Wang Wang Crispy Curry Puff" heading with today's date.
2. Consolidated box breakdown table, grouped by mooncake type. Within each type, one row per
   box size that was actually ordered: Box size | Number of boxes | Pieces | Subtotal.
   Follow each type with a per-type total row. Skip box sizes nobody ordered.
3. Grand total row: total boxes, total pieces, total dollars.
4. Per-person breakdown table: Name | Order | Pieces | Total | Notes.
5. Three export actions:
   a) "Copy for WhatsApp" — copies plain text to the clipboard in EXACTLY this shape:

      🥮 Yam Mooncake Group Order — Wang Wang Crispy Curry Puff

      NO YOLK ($9.50/pc)
        Box of 2 x 3
        Box of 4 x 1
        = 10 pcs — $95.00

      SINGLE YOLK ($10.50/pc)
        Box of 1 x 2
        Box of 4 x 2
        = 10 pcs — $105.00

      DOUBLE YOLK ($11.50/pc)
        Box of 1 x 1
        Box of 2 x 1
        Box of 4 x 1
        = 7 pcs — $80.50

      ─────────────
      TOTAL: 11 boxes, 27 pcs — $280.50
      From 9 people

      (That is a worked example of the format — generate the real numbers from the data, omit
      types nobody ordered, and show a toast confirming the copy.)
   b) "Download CSV" — one row per order line, columns:
      Name, Mooncake Type, Box Size, Boxes, Pieces, Line Total, Notes
      followed by a blank row and a TOTAL row with total boxes, pieces and dollars. Filename
      like mooncake-order-2026-09-03.csv.
   c) "Print / Save as PDF" — calls window.print(), with an @media print stylesheet that
      hides the nav, buttons and export controls, forces a white background and black text,
      and keeps both tables on the page without clipping.

## DESIGN
Warm, festive Mid-Autumn feel — appetising, not corporate:
- Palette: deep festive red (#8C1D18) as primary, warm gold (#C9A227) as accent, soft cream
  (#FDF6EC) page background, near-black (#2A211C) text.
- Header: subtle full-moon/crescent motif behind the title (CSS gradient circle or inline
  SVG). No stock photos, no image URLs.
- Rounded cards (12–16px radius) with soft shadows, generous whitespace, a clean readable
  sans-serif with slightly heavier headings.
- Light theme only — set an explicit background and text colour, do not rely on the
  browser theme.
- Mobile-first: single column at 375px with comfortable tap targets, expanding to a two-column
  layout (form beside the totals) from 768px up. Tables must scroll horizontally inside their
  own container rather than making the page scroll sideways.

## ACCEPTANCE CHECKS
Before you finish, verify:
1. Two different people can submit orders and both appear in the shared table.
2. An order of "box of 4 double yolk x 2" reads 8 pcs and $92.00.
3. Editing an order updates the shared table and all totals; deleting an order removes its
   items too.
4. "Copy for WhatsApp" produces the format above with real numbers that add up.
5. The CSV downloads and opens correctly in a spreadsheet.
6. "/summary" prints without buttons or clipped tables.
7. The order page is usable at 375px wide with no horizontal page scroll.
```

---

## Section 2 — Follow-up prompts

Paste any of these later, one at a time, as separate messages.

**Protect other people's orders with a passphrase**
```text
Add a light organiser gate. Anyone can still add or edit their OWN order (matched by the name
they typed, remembered in localStorage). Editing or deleting an order that is not theirs
prompts for an organiser passphrase, stored as a Supabase secret and checked in an edge
function — never hardcoded in the frontend. Unlocking persists for the session.
```

**Add an ordering deadline**
```text
Add a cut-off deadline. Store a single settings row in Supabase with a `closes_at` timestamptz
that the organiser can edit on /summary. Show a countdown in the header on the order page.
When the deadline passes, disable the form and all edit/delete buttons, and show "Ordering
closed" with the final totals still visible. Exports keep working after closing.
```

**Switch to per-box pricing**
```text
Change pricing from per-piece to per-box. In the pricing config, give each mooncake type a
price for each box size (box of 1, 2 and 4) instead of a single per-piece price. Line total
becomes box_price x box_count. Update the price cards to show a price per box size, and update
every total, the WhatsApp text and the CSV accordingly.
```

**Track who has paid**
```text
Add a boolean `paid` column to orders, defaulting to false. Show a paid/unpaid toggle in the
shared orders table and on /summary, plus a summary line "Collected $X.XX of $Y.YY, N people
outstanding". Include a Paid column in the CSV export.
```

**QR code for the office**
```text
Add a QR code on /summary that encodes the order page URL, with a "Print QR poster" button
that prints just the QR code, the app title and the three prices on one page — for pinning up
in the pantry.
```

**Group by team**
```text
Add an optional "Department / team" text input to the order form and a Department column to
the shared table. On /summary, add a per-department breakdown (people, pieces, dollars) above
the per-person table, and include Department in the CSV.
```
