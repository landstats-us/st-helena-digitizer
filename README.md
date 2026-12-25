# Landstats Now Offers the First and Only Complete Parcel Layer for St. Helena Parish, Louisiana

> **License:** Creative Commons Attribution-**NonCommercial** 4.0 International ([CC BY-NC 4.0](LICENSE)) — **noncommercial** use only. For commercial licensing, contact [hello@landstats.com](mailto:hello@landstats.com).

![The First & Only Complete Parcel Layer for St. Helena Parish — built from 24,453 scanned clerk pages, irregular headright grants, and 60 years of deeds across tiger_data.county_4326 (262,155.9 ac)](docs/images/st-helena-parish-hero.webp)

**Announcement: Landstats now offers the first and only complete parcel layer for St. Helena Parish, Louisiana (FIPS `22091`).** While major commercial parcel vendors list almost nothing here — Regrid ships **55 records** (every single one owned by a single timber lessee, `Soterra Leases, LLC`) and ReportAll lists **7 parcels** — our dataset delivers **9,879 active, topologically valid parcel polygons** linked to the 2026 STAX certified tax roll across the parish's **262,155.9-acre** Census boundary (`tiger_data.county_4326`). Explore it live at **[portal.landstats.com/louisiana/st-helena](https://portal.landstats.com/louisiana/st-helena)**.

St. Helena Parish does not publish a downloadable GIS parcel layer. What exists instead is a clerk's vault full of scanned deeds, subdivision plats, estate partitions, highway takings, and correction acts — plus a certified tax roll where legal descriptions routinely disagree with both the deeds and the map. Building a real parcel fabric here is not a single "trace the map" script. Even compared with [digitizing Cornish, Maine's scanned tax maps](https://landstats.com/latest-news/from-pdf-to-parcels-cornish-maine) or [reconciling Baca County's 1887 plats](https://landstats.com/latest-news/lots-blocks-and-parcels-baca-county-colorado), St. Helena is a full historical reconstruction problem: French and Spanish headright grants cut diagonally across standard PLSS sections, nineteenth-century calls measured in chains and pines sit beside modern GPS plats, and decades of deeds overlap until you replay them in chronological order.

Here is what you actually have to figure out at each of the five stages — and one real, hard case from St. Helena Parish that shows why every shortcut fails.

| Pipeline metric (Dec. 25, 2026 snapshot) | Count | Notes |
| --- | --- | --- |
| Clerk documents queued | **8,057** | 5,971 cash-sale deeds, 1,098 plats, 821 partitions, 124 corrections, 42 ROW docs, 1 misc. deed |
| Scanned pages OCR'd (`glm-ocr`) | **25,055** | Across all five conveyance tables (298,179,982 exact OCR tokens) |
| Active valid parcel polygons | **9,879** | 100% `ST_IsValid`; 3,049 recorded deeds, 1,969 plats, 3,054 roll legals, 1,781 partitions, 10 public/state, 16 other |
| Archived superseded versions | **8,616** | Preserved via trigger during chronological carve/supersede replay (1967–2026) |
| Closed COGO traverses | **3,411** | Coordinate geometry; **0.008 ft** median misclosure (~0.10 inch) |
| Logged digitization errors | **4,640** | Unresolvable POBs, missing plat pages, road stationing, undivided interests |
| 2026 STAX roll accounts reconciled | **7,547 / 7,613** | 99.1% of real-estate accounts matched/digitized (all w/ UIDs, 11,225 links) |

## 1. OCR, understand, and map the relationships between every deed

If you treat each deed in isolation, you immediately drown in duplicates, contradictions, and orphan tracts. A 1994 family partition looks like it sits on top of a 1985 subdivision plat, which cuts a 1982 resurvey, which slices a 1967 cash deed, which refers back to a 1928 survey recorded forty years before the clerk's digital index even starts. Before we try to solve geometry globally, we have to turn raw scans into a **directed lineage graph**.

Running `glm-ocr` across **25,055 scanned pages** gave us machine-readable text for all **5,971 cash-sale deeds** (plus plats, partitions, corrections, and DOTD right-of-way acts). From that text — paired with clerk metadata where it exists, and cross-checked against page stamps when index fields are blank — we extract structured citation keys: prior `COB`/`MOB` book-and-page references, instrument numbers, surveyors and plat dates, section/headright/township/range tokens, grantors and grantees, and highway project stationing. Across the cash-sale deeds alone:

- **3,527 deeds (60.4%)** cite a prior **Book & Page** (`COB` or `MOB`).
- **3,752 deeds (64.3%)** reference a **plat or survey**.
- **727 deeds (12.5%)** reference a **partition**.
- **60 deeds (1.0%)** explicitly cite a **correction**.

Raw OCR is only the start, because scanned survey sheets routinely garble punctuation and numerals — turning `5/8" REBAR` into `5% REBAR`, `11.066 ACRES` into `1L066 ACRES`, and `S89°04'51"E` into `S89'04'5'E` (all actual outputs from our OCR pass on St. Helena). Understanding a deed means parsing those tokens against domain constraints, linking book/page stamps back to the right record, and keeping every typed edge (*cites survey*, *resurvey of*, *partition of*, *ROW taking*, *subdivides*, *superseded by*) intact in the graph.

![Animated SVG diagram showing how scanned St. Helena clerk pages pass through glm-ocr, extract citation keys, build a directed lineage graph for Lot 1 of Section 83 T2S-R4E (1928 to 2026), flag a 346-foot north shift in a 1994 partition, and resolve the true parcel footprint](docs/images/st-helena-deed-graph-animated.svg)

*Animated SVG (loops every 12 seconds): real citation graph for Lot 1, Section 83, T2S-R4E, ending in its actual EPSG:3452 parcel geometry. Honors `prefers-reduced-motion`.*

**Hard example — Lot 1, Section 83, T2S-R4E (1928–2026):** On paper, this single 30.50-acre tract generated **22 distinct polygon records** (7 active, 15 superseded) spanning nearly a century:

- **1928 root survey (`COB 25/169`):** C. Percy lays out 30.50-acre Lot 1 in irregular Section 83.
- **1967 cash deed (`sthelena_175480037`, `COB 64/385`):** Conveys an undivided 1/4 interest citing Percy's 1928 Lot 1 — but carries a clerical bearing typo, `"South 98.75 degrees West 24 Chains"` (a quadrant bearing over 90° is geometrically impossible; it throws the line roughly 270 ft north into Section 82 and bloats the tract to 34.02 acres), and omits the west-line distance altogether.
- **1979 highway takings (`COB 107/115` & `108/188`):** Two Louisiana DOTD right-of-way deeds for State Project `61-07-21` slice Parcels `5-10` (0.07 ac) and `5-9` (0.44 ac) diagonally across the LA Hwy 10 frontage using survey stationing rather than metes and bounds.
- **1982 partition & resurvey (`COB 132/175–178`):** Philip G. Holland resurveys Percy's 1928 Lot 1 (closing to `0.1606 ft`, `1:31,112`, 30.06 ac net) and splits it into Tracts 1 and 2 (15.03 ac each) — even though the 1982 partition's typed body still copied the 1967 deed's `S 98.75° W` typo verbatim!
- **1985 subdivision plat (`COB 158/150`):** Splits Tract 2 into Lots A, B, and C (5.01 ac each), tied directly to a found 2½-inch iron pipe at the Section 83/82/14 corner.
- **1994 re-partition (`doc 11177930`):** Re-describes Lots A, B, and C — but when initially built from its text alone, it drifted **346 feet too far north** and cut right through the 1985 lots.

How did we untangle it? **The graph revealed it was all one tree.** Linking the 1967 deed and 1982 partition body back to Holland's 1982 resurvey plat resolved the impossible `S 98.75° W` call (likely transposed from `S 89.75° W`) and caught a ~4° magnetic-declination shift since 1928 (`S 11°49' W` vs. `S 7.75° W`). Linking the 1994 partition back to the 1985 monumented plat let us restore [Lot A](https://portal.landstats.com/louisiana/st-helena/parcel/ff61c9ae-5af3-141c-ddc9-98e58c6019ec), [Lot B](https://portal.landstats.com/louisiana/st-helena/parcel/2dac4557-61c9-ed2f-3aa3-d583297d4e5e), and [Lot C](https://portal.landstats.com/louisiana/st-helena/parcel/0e88f003-7afa-f777-b9b3-79c7ab92e058) flush on the found iron pipe with **0.000 m² overlap** among the three lots, while retaining the carved 1967 remainder (2.47 ac), [Tract 1](https://portal.landstats.com/louisiana/st-helena/parcel/6e8802bf-c395-3e55-b929-515b97971805) (13.11 ac net), and both DOTD highway strips (0.51 ac).

## From the clerk's vault: what actually shows up in a deed feed

It is easy to assume a county clerk's conveyance feed is neat stacks of modern typed deeds. In reality, you are decoding 1967 calls tied to fat pine stakes and fence rows, scans uploaded 90° sideways, and cursive ink surveys from 2013. Here are five real St. Helena Parish scans straight from our queue:

![Two real St. Helena Parish clerk scans: a 1967 Georgia-Pacific cash deed (doc sthelena_164677294, COB 63/142, 232.39 ac) describing corners by fat pine stakes, post oaks, black oaks, a 20-inch white oak on a creek bank, blazed pines, and fence rows, and a sideways 2024 Benchmark Group survey plat (doc 16037742) whose rotated Surveyor's Certification box caused glm-ocr to hallucinate MURDER CERTIFICATION](docs/images/st-helena-wild-scans-vault.webp)

*Left: A 1967 232.39-acre deed ([`COB 63/142`](https://portal.landstats.com/louisiana/st-helena/parcel/0fa7ea58-888d-e6de-d93b-a23b8cb15eda)) anchored to perishable landmarks — a `fat pine stake`, post oaks, black oaks, a `20 inch White Oak standing on the East bank of a creek about 20 links wide`, blazed pines, and fence rows — plus an 8-acre less-out citing the `South margin of raod`. Right: When a 2024 Benchmark plat was scanned 90° sideways, reading it unrotated turned `SURVEYOR'S CERTIFICATION` into `"MURDER CERTIFICATION"`.*

![Three difficult actual St. Helena Parish survey plats: a speckled sideways 1970 Ansil Bickford survey (COB 73/197) with missing page 1 and ink strike-overs, a hand-lettered 2013 L. L. Higginbotham resubdivision plat (COB 299/79), and the stamp-covered 1985 Philip G. Holland plat (COB 158/150) used in Stage 1's animated lineage graph](docs/images/st-helena-wild-scans-plats.webp)

*Three real plats that break naive OCR: missing pages and ink strike-overs (1970), hand-lettered cursive bearings (2013), and clerk stamps stamped directly over the top bearing of Stage 1's Lot 1, Section 83 plat (1985).*

## 2. Digitize each deed into a polygon from the legal description or plat map

<img align="right" width="42%" src="docs/images/st-helena-cogo-capline-typo.webp" alt="Vertical forensic comparison of Capline Pipeline Tract L-11 (COB 64/416, 1967) in Section 32 T1S-R5E: Panel A shows the literal typed tie throwing 2.18 of 3.013 acres into SE/4 and 278 feet southwest of Firetower Road; Panel B shows flipping S to N on tie 1, dropping 100 percent of the tract inside SW/4 NE/4 parallel to Firetower Road within 0.29 degrees with 0.000 ft closure, above the three clerical slips and a bar chart of 4,640 logged digitization errors" />

Once you know which document governs which tract, you have to turn words and drawings into coordinates. We built a dedicated **COGO** (coordinate geometry — turning bearings, distances, and curves from a legal description into X/Y polygon coordinates) toolkit ([`sthelena_cogo.py`](src/sthelena_plss/sthelena_cogo.py)) that parses quadrant bearings (including older unit-dropped forms like `S 89°35' E` and decimal-degree bearings), converts historic **chains** (`1 ch = 66 ft`) and poles/links into feet, untwists crossed quadrilateral bowties, handles curved arcs and chords, runs Bowditch/compass closure adjustment, and rejects anything that collapses into a sliver or fails basic validity. Across **3,411 closed traverses** in our active table, the **median misclosure is 0.008 feet** — less than a tenth of an inch.

Just as important is knowing when *not* to draw a polygon. Whenever a document lacks a defensible point of beginning, references an unlocated highway station, conveys only an undivided fractional interest with no bounds, is missing its attached plat page, or describes non-land (timber leases, stock sales, oil/gas leases, powers of attorney), our workers log a structured error instead of guessing. That discipline produced **4,640 documented error records** — led by **1,568** unresolvable POB anchors, **902** unresolved road-stationing calls, **459** undivided interests with no bounds, and **327** missing plat pages.

**Hard example — [Capline Pipeline Tract L-11](https://portal.landstats.com/louisiana/st-helena/parcel/120-firetower-road-la/a25bb1e0-177b-6f9e-126e-bee0a6756fc9) (`sthelena_165774588`, `COB 64/416`, Aug. 31, 1967):** A Sale of Land conveying a 375 × 350 ft valve/station tract to Shell Pipe Line Corporation starts with a classic St. Helena landmark — *"a hewed pine knot marking the Southwest corner of the Southwest Quarter of the Northeast Quarter of Section 32, Township 1 South, Range 5 East"* — and packs **three separate typing slips** into two paragraphs:

- **Flipped tie direction:** `"thence South 49° 07'27" East 344.45 feet"` (before a second leg, `N 62°43'33" E 325.77 ft`).
- **Dropped cardinal letter:** `"Thence North 42° 23'33" 375 feet"` (omits `East`).
- **Dropped decimal point:** `"containing 3013 acres of land, more or less"` (really **3.013 acres**: `375 × 350 / 43,560 = 3.013085 ac`).

How did we prove the fix wasn't a guess? Plot the literal OCR tie first: `dx = +550.00 ft, dy = -76.13 ft` drops **2.18 of the 3.013 acres (72%) outside SW/4 NE/4 into the wrong quarter (SE/4)** and strands the parcel's road-frontage corners **278.1 ft and 276.4 ft southwest of Firetower Road**. Now flip *only* the single letter `S` to `N` in tie 1. Exact `dx = +550.00 ft` is preserved, `dy` jumps to `+374.70 ft`, **100% of the tract lands inside SW/4 NE/4**, and the deed's 350-foot `S 47°36'27" E` road edge lines up at azimuth **132.39° against Firetower Road's 132.68°** — a **0.29°** match! A pure perpendicular shift of `-54.21 ft` seats the edge flush on the centerline (matching the exact 3-acre exception cited in parent partition `PART-11153989`), with **0.000 ft closure** and **3.013085 ac vs. 3.013 ac stated (+0.003%)**.

<br clear="both" />

## 3. Georeference the polygon against section corners, roads, and neighbors

A traverse that closes to a hundredth of a foot can still sit in the wrong county — or 150 feet into someone else's pasture — if its anchor is wrong. In Louisiana's Florida Parishes, georeferencing is where most naive pipelines quietly break. Three traps bit us right away:

- **Meridian label collisions in SONRIS:** State PLSS layer 13 reuses township/range/section strings across meridians. Out of **1,778 section polygons** fetched for St. Helena's labels, only **699** actually intersect the parish (`-90.911°` to `-90.567°`). The other **1,079 strays** sit in another meridian up to ~100 miles west (to **`-92.230°`**)! Worse, statewide PLSS layers also carried eight township-scale polygons mislabeled as single sections (up to **23,437 acres** for one "section"!). Every anchor table now clips strictly against the Census parish boundary and drops bogus oversized sections.
- **Offset public street layers:** In Greensburg (Sections 59 & 60), raw `tiger.edges` street centerlines sit roughly **15 meters north-northeast** of true ground. Anchoring downtown town lots to Overture roads/buildings and verified monumented surveys avoids shearing an entire block off the pavement.
- **Irregular headright corners that disagree with ground truth:** In St. Helena's Spanish and French headrights, a corner on the digitized SONRIS grid can easily sit **150 to 215 feet** from the iron pipe surveyors actually measure from. (Across our active fabric, **2,675** parcels anchor to SONRIS/PLSS corners, **2,675** to adjoiners/existing parcels, **700** to road centerlines/intersections, **128** to DOTD stationing, and **126** to resolved landmarks/monuments.)
- **Drifting river and creek lines:** **1,198 active parcels (12.1%)** call a waterway as a boundary — including the **Tickfaw River** (202 parcels), **Amite River** (86), and **Darling Creek** (43) — and raw USGS hydrography doesn't always follow the modern channel. Across **543 compared segments**, USGS flowlines deviate from the bare-earth channel bed by a **median of 30.8 feet** (95th percentile 69.2 ft), and along the meandering **Amite River** the average median offset jumps to **114.8 feet** (peaking at **3,033 feet** where the river cut a new course). We built a dedicated **765.5-mile LiDAR-traced channel layer** (547 segments — 543 traced from elevation plus 4 hand-corrected beds totaling 7.5 miles along shifted channels) so riparian boundaries snap to real terrain rather than stale lines.

![Three-panel georeferencing visual: Panel A maps 1,778 fetched SONRIS layer 13 polygons showing 1,079 meridian strays stretching to -92.23 degrees west versus 699 inside St. Helena Parish; Panel B breaks down anchor methods across all 9,879 active parcels; Panel C zooms into Section 38 T4S-R6E showing CORR-11124450-FIXED shifted +83.6 ft E and +174.0 ft N (193.0 ft, -0.083 deg rotation) from the raw SONRIS NW corner to lock flush onto Hano Road and agree with Leonard Chapel Road within 0.39 ft](docs/images/st-helena-georeference-hano-rd.webp)

**Hard example — Solving the NW corner of Section 38, T4S-R6E ([`CORR-11124450-FIXED`](https://portal.landstats.com/louisiana/st-helena/parcel/934-hano-road-la/c759a616-3175-5b43-81c9-f502c9e9014c)):** Built directly from the raw SONRIS NW corner at `(3519009.1, 801197.3)` in EPSG:3452, this 1.00-acre correction tract closed cleanly (`0.009 ft`) — and landed **~150 feet east of Hano Road**, directly violating the deed's own road call. Rather than rubber-sheeting one polygon to fake a fit, we solved the shared Section 38 NW corner at **`(3519092.7, 801371.3)`** — a rigid **`+83.6 ft E, +174.0 ft N` (193.0 ft)** shift with a **`-0.083°`** bearing rotation.

Four independent ground checks locked in simultaneously: Leonard Chapel (Bagal) Road's centerline fell **913.9 ft west** of the solved corner (deed: **913.51 ft** — 0.39 ft off); Hano Road fell **152.0 ft west** (plat: **154.44 ft**); the `S 29°39' E` west boundary then rode Hano Road continuously for **5,000 feet**; and the closing course measured **289.59 ft** against **289.58 ft** deeded. Even better, that same tract later matched a 2021 mortgage (`sthelena_121520`, 934 Hano Rd) that had recycled the broken pre-2004 description with a **208.69-foot misclosure**!

When there is no section corner anywhere in the deed — like DOTD bridge right-of-way `UNANCH-11126886` (`COB 201/470`, 1993) — we triangulate landmarks instead: intersecting **NHDPlus Day Branch** with **DOTD LRS Newman Road Log Mile 1.7700**, corroborated by both co-grantors' surveyed corner vertices and situs addresses along Newman Road, placed a rigid 50 × 50 ft strip rotated `-23.781°` directly on the crossing with zero non-parent overlap.

## 4. Analyze partitions and corrections, then replay them on top of deed history

Real property boundaries are a *state machine*, not a static pile of shapes. When an heirship partition divides a 100-acre estate into twelve lots, or a correction deed replaces an erroneous survey twenty years later, the older parent polygon is still sitting in the deed book. If you leave both active, you double-count the land. If you delete the older row blindly, you destroy the audit trail needed to verify every neighbor.

Our database enforces chronological replay with an archive trigger that moves every replaced or pre-carve geometry into an archive table (**8,616 archived versions** as of December 25, 2026) while keeping the active parcels table clean. The precedence rules are conservative and transparent:

- **Newer recorded date wins over older parents** (and overrides source-table priority — a newer surveyed deed or correction beats an older plat). Equal recorded dates break in favor of the smaller, more specific carve.
- **Supersede vs. carve:** A newer instrument fully supersedes an older one when overlap dominates both shapes (`fo >= 0.75` and `new >= 0.85 × old`, or `fo >= 0.65` and `new >= 1.25 × old`), or whenever carving leaves a remainder smaller than `max(5% of original area, 0.05 ac)`. Otherwise, the newer child polygon carves its exact footprint out of the parent, leaving the net remainder active with lineage notes (`[carved <child_uid>]`).
- **Protect public lands & genuine surveys:** PADUS and state background polygons are excluded from private-parcel carving churn, and our conservative reconciliation pass intentionally leaves ambiguous partial-survey overlaps intact for manual review rather than silently chewing up adjacent tracts.

![Four-frame chronological map filmstrip of Section 26 T3S-R6E showing real active and archived polygons from 1978-1987 base deeds, 1988-1991 including the 3.69-acre possession-line strip sold without warranty, 2005-2023 Ballard Tracts A and B and a 14.40-acre plat carving the 1988 deed, and December 2025 correction deed sthelena_130920 (11.066 ac, 0.03 ft closure) superseding the 1991 strip via a found rebar, above a histogram of 8,616 archived superseded polygon versions from 1967 to 2026](docs/images/st-helena-chronology-replay-sec26.webp)

**Hard example — Section 26, T3S-R6E ([`CORR-sthelena_130920`](https://portal.landstats.com/louisiana/st-helena/parcel/99-case-meadows-road-la/63a216c0-6e75-137a-83c0-81bea58dd0bd), Dec. 9, 2025):** Trace the four panels above from left to right and you can watch 48 years of Louisiana property law replay in real coordinates:

- **1978–1987:** Base deeds lay down a 264-acre parent (`CSALE-11139482`, later carved down to 141.15 ac and then **114.68 ac** net remainder), a 60-acre tract (`11139552`), a 3.555-acre tract (`11139481`), and a 2.465-acre deed pair (`16089577` → `16089576` → `-FIXED`).
- **1988–1991:** A 27-acre conveyance (`11137273`) and 62.18-acre deed (`11133959`) arrive, along with a long, thin **3.69-acre strip** (`CSALE-11133960`) — a *sale without warranty along a possession line*, not a clean surveyed boundary.
- **2005–2023:** The Ballard survey plat ([`PLAT-11145449`](https://portal.landstats.com/louisiana/st-helena/parcel/c635b8c3-55b3-a7df-115e-47b159bb87ac), Tracts A & B) monuments a found rebar corner, and in September 2023 a **14.399-acre survey plat** ([`PLAT-15034494-TRACT-3`](https://portal.landstats.com/louisiana/st-helena/parcel/highway-1047-la/dc3386bb-ce18-3f9a-c54f-1b3871439185), `0.006 ft` closure) supersedes the older 1988 27-acre deed.
- **Dec. 9, 2025 correction deed ([`sthelena_130920`](https://portal.landstats.com/louisiana/st-helena/parcel/99-case-meadows-road-la/63a216c0-6e75-137a-83c0-81bea58dd0bd)):** Attaches a **July 31, 2001 Lanier survey** of **11.066 acres** closing to **0.03 ft** (and showing adjacent neighbors Case 5.00 ac and Covelli 7.00 ac). Applying the raw section tie left the shared rebar slightly off Ballard's corner, so we shifted the survey frame **`38 ft S, 2 ft E`** to seat the found rebar cleanly on [`PLAT-11145449-TRACT-B`](https://portal.landstats.com/louisiana/st-helena/parcel/c635b8c3-55b3-a7df-115e-47b159bb87ac). Cross-checking tax roll [account `39412`](https://portal.landstats.com/louisiana/st-helena/parcel/290-fawn-run-la/0b8c5bf8-ef4f-cf28-be46-6eb50ecd070c) confirmed the backstory: a quitclaim in `COB 252/148` relinquished any claim to those 11.066 acres — formally retiring the 1991 3.69-acre possession-line strip (dotted red outline in Panel 4).

## 5. Join everything to the 2026 certified tax roll

<img align="left" width="42%" src="docs/images/st-helena-taxroll-join-sec33.webp" alt="Vertical tax roll reconciliation visual: Panel A accounts for all 7,613 real-estate accounts on the 2026 STAX roll (3,810 matched existing, 3,737 digitized from roll, 66 unmapped land); Panel B maps Township T3S-R6E showing Account 44396's typo 'Sec. 53' pointing 28,030 feet (5.31 miles) away from the actual parcel on LA 1045 in Section 33; Panel C zooms into Section 33 showing Account 44396 (1.012 ac) 148.8 feet from neighbor Account 42507 inside the 1967 parent tract COB 64/346" />

Even a clean geometric fabric built from deeds and plats isn't a parcel dataset until it connects to the assessor's roll — because the roll is what tells you *who currently owns what* and which accounts are bundled multi-tract holdings.

Joining is not a simple SQL `JOIN` on `book_page` or `section`. Real tax rolls bundle dozens of tracts onto a single timber-company account (account **`4721`** links to **108 distinct parcel UIDs**, and **`55087`** links to **105**!), drop leading digits, transpose pages (account **`52316`** writes `Sec 43` instead of `42` and cites `B309-P262` for a deed recorded at `COB 309/242`), mangle township labels (account **`7971`** literally reads `T2S-R43` for `T2S-R4E`), and omit exceptions already carved out of parent tracts (account **`55558`** tracks `66.43 - 1.95 = 64.48 ac`, `58.12 - 5.00 - 1.02 = 52.10 ac`, and `40.35 - 1.00 = 39.35 ac` across three separate headright slices).

**Hard example — [Account `44396` (`2848 Highway 1045`)](https://portal.landstats.com/louisiana/st-helena/parcel/2848-highway-1045-la/775de069-a291-4406-5774-c127b79fe43b):** Trust the tax roll's structured section column blindly and you land in **Section 53, T3S-R6E** — a completely different corner of the township where Highway 1045 doesn't even exist. Measured directly in PostGIS (EPSG:3452), real Section 53 sits **28,029.9 feet (5.31 miles)** from the true parcel (25,077.8 ft from Section 33's boundary), and LA 1045 never comes within **20,543.5 feet (3.89 miles)** of Section 53.

Here is how multi-signal reconciliation cracked it cleanly:

- **Situs road & neighbors:** Account `44396`'s street address is `2848 Highway 1045`. Neighboring accounts right across and down the road — [`42507` at `2822 Highway 1045`](https://portal.landstats.com/louisiana/st-helena/parcel/2822-highway-1045-la/104c0bee-2f0b-17b9-3bf8-4cf26b47a8c2) and [`45369` at `2919 Highway 1045`](https://portal.landstats.com/louisiana/st-helena/parcel/2919-highway-1045-la/ad6bb2e1-1995-a783-e9f7-efa7a3d82af5) — are both correctly listed in **Section 33, T3S-R6E**.
- **Full deed-chain corroboration:** Even though the clerk index left `book_page` blank on the 1994 Community Property Settlement (`doc 11198587`, Suit 12,042), reading the OCR'd stamp matched it to the roll's citation `B171-P30`, closing the chain all the way back to the 1967 18-acre parent (`COB 64/346`), the 1979 210 × 210 ft deed (`COB 106/317`), and Gilbert Sullivan's 1980 RLS #355 survey (`COB 111/443`, `1.0124 ac` vs. `1.01 ac` stated).
- **Spatial lock:** The resulting polygon, [`CSALE-11198587-1-01-AC`](https://portal.landstats.com/louisiana/st-helena/parcel/2848-highway-1045-la/775de069-a291-4406-5774-c127b79fe43b), sits cleanly on Highway 1045 just **148.8 feet** from [`acct 42507`](https://portal.landstats.com/louisiana/st-helena/parcel/2822-highway-1045-la/104c0bee-2f0b-17b9-3bf8-4cf26b47a8c2), carved strictly out of its 1967 parent with zero overlap against unrelated parcels. (And a stray cross-reference in our own QA notes even caught an unrelated account in Section 46 T4S-R5E that had cited this UID by mistake.)

<br clear="both" />

## Up close in Greensburg: deeds, geometry, and tax attributes tied together

Zoom into downtown Greensburg — St. Helena's county seat — and every lot lines up cleanly along LA Highways 10, 37, and 43 with full deed-book citations, COGO closure metrics, assessed values, and situs addresses attached:

![Zoomed-in map of downtown Greensburg, LA showing 329 active parcels along LA Highways 10, 37, and 43 with attribute cards highlighting four well-covered parcels: Acct 8002934A (6151 Hwy 10, COB 63/446, 0.0000 ft closure), Acct 8005077 (McGuff St, COB 343/578, 0.0000 ft), Acct 8002967 (5831 Hwy 10, COB 289/125, 3.125 ac, 0.0029 ft), and Acct 58156 (90 College St, COB 205/430, 0.0000 ft)](docs/images/st-helena-greensburg-zoom.webp)

Inspect the four highlighted Greensburg parcels directly on the [St. Helena Parish portal](https://portal.landstats.com/louisiana/st-helena): [#1 6151 Highway 10 (`COB 63/446`)](https://portal.landstats.com/louisiana/st-helena/parcel/3e82d387-c3e6-47c8-c128-5f1a6548a86b) · [#2 McGuff Street (`COB 343/578`)](https://portal.landstats.com/louisiana/st-helena/parcel/mcguff-street-greensburg-la/a19b453d-77b2-7f58-72ba-8c4743585c81) · [#3 5831 Highway 10 (`COB 289/125`)](https://portal.landstats.com/louisiana/st-helena/parcel/5831-highway-10-greensburg-la/36a031bf-6745-0e6f-8580-35a65f1edd39) · [#4 90 College Street (`COB 205/430`)](https://portal.landstats.com/louisiana/st-helena/parcel/90-college-street-greensburg-la/3b7ec0ad-5f1a-3da2-5210-aa3a9e61ed82).

## How Landstats compares with Regrid and ReportAll in St. Helena Parish

Both major national parcel vendors market "100%" U.S. coverage. Here is what their public Data Store pages and live map layers actually show for St. Helena Parish, Louisiana on **December 25, 2026**, side by side with our layer across the exact same parish extent:

![Ultra-high-resolution three-panel side-by-side comparison of St. Helena Parish, Louisiana (tiger_data.county_4326): Left, Regrid Data Store map draws only 55 records all owned by Soterra Leases, LLC (refreshed 2023-09-26, 0% addresses and tax values); Middle, ReportAll coverage map shows only 7 parcels in District 4 at the far southern border (updated 2026-Q3); Right, Landstats draws 9,879 active valid parcels covering 98.3% of the parish on a 200 m grid](docs/images/st-helena-regrid-reportall-landstats.webp)

| St. Helena Parish, LA (FIPS 22091) | Regrid | ReportAll | landstats.com |
| --- | --- | --- | --- |
| **Parcel count** | 55 | 7 | **9,879 active valid** |
| **Where the parcels are** | All 55 owned by `Soterra Leases, LLC` | All 7 in District 4 (0 in every other district) | **98.3% parish grid coverage** |
| **Addresses & values** | 0% addresses, 0% parcel value, 0% deeded acres | Not published on store page | **2026 STAX roll linked** |
| **Data vintage** | Last refreshed 2023-09-26 | Last updated 2026-Q3 | **Dec. 25, 2026 (live pipeline)** |

*Methodology note: Regrid figures and geometries come from Regrid's public St. Helena Parish store page (`app.regrid.com/store/us/la/st-helena`), its public 20-row `sample.csv` (all 20 rows owned by `Soterra Leases, LLC`), and its public vector tiles (`tiles.regrid.com/api/v1/parcels`, filtered to the 55 `LA_STHE_*` records; 189 tiny neighbor-parish border slivers totaling 0.3% area are excluded). ReportAll figures and coverage footprint come from `reportallusa.com/store/louisiana/22091` and `reportallusa.com/images/coverage/22091.png`, all retrieved December 25, 2026.*

## A team effort — and 36 billion inference tokens

No single model built St. Helena Parish. Reading 25,055 scanned pages, tracing century-old deed chains, writing COGO parsers, solving stubborn headright anchors, and reconciling 7,613 real-estate tax-roll accounts took an ensemble of frontier and fast local models working side by side. Across session telemetry and database OCR records, here is the token footprint for every session touching St. Helena Parish:

| Model family | Models employed | Tokens* | Primary role |
| --- | --- | ---: | --- |
| **Claude** | Opus 5.5/5.6, Sonnet 5.5/5.6, Haiku 5.5, Fable 5.2 | **17.17B** | Pipeline architecture, COGO & replay engine, and parcel digitization |
| **Gemini** | 4 Hydrogen, 4 Carbon, Helium | **11.90B** | High-volume deed, plat, and partition digitization |
| **Supporting: `glm-ocr`** | `glm-ocr` | **298M** *(exact)* | 25,055 scanned clerk pages (272.2M prompt + 26.0M completion) |
| **Supporting: others** | DeepSeek (v4.1-flash, v4-flash), Inkling (2 mini, -max), Qwen4, Qwen3.8 (flash-next, 27B), Nemochonk, GLM-5.3 | **6.39B** | Tax-roll matching, reasoning, QA sweeps, and cross-county pipeline tooling |
| **Grand total** | — | **~35.77B** | 92–97% prompt-cache reads across multi-turn agent loops |

*\*Token methodology note: `glm-ocr` is exact from PostgreSQL OCR metadata across all 5 conveyance tables (298,179,982 tokens). Agent totals sum measured, deduplicated token logs across every session referencing St. Helena Parish or FIPS `22091` at least once (5,194 of 5,757 Gemini-heavy conversation logs carry per-turn counters, with 563 early logs accounting for under 3 MB of text; streaming chunks are deduplicated by message ID so nothing is double-counted). Total processed volume is dominated by multi-turn prompt-cache reads (92.5% in Gemini logs, 97.2% in Claude logs; 146M Gemini output tokens and 67M Claude output tokens). Shared router-level Langfuse telemetry is not tagged by county, so it is excluded here rather than mixing in other counties' workloads; direct batch calls outside session logs are likewise uncounted, making the "Supporting: others" row a conservative lower bound.*

## Announcement: the first and only complete parcel layer for St. Helena Parish

**Starting today, Landstats offers the first and only complete parcel layer for St. Helena Parish, Louisiana.** Every polygon stays auditable: it carries its `document_id`, `recorded_date`, `anchor_type`, `closure_ft`, and human-readable `build_notes`; every superseded parent lives on in the archive; and every unplaceable record is logged honestly instead of painted over with a guess. Easy counties hand you a GeoPackage and a clean primary key — hard counties like St. Helena are what separate a real nationwide cadastre from a patchwork of vendor exports.

Browse St. Helena Parish live at [portal.landstats.com/louisiana/st-helena](https://portal.landstats.com/louisiana/st-helena). Learn more about our [data-processing pipeline](https://landstats.com/documentation/data-processing), get St. Helena Parish as part of our [US Nationwide Parcel Dataset](https://landstats.com/products/us), or email [hello@landstats.com](mailto:hello@landstats.com) for a sample or licensing quote.

---

## Repository layout

| Path | Purpose |
| --- | --- |
| `sthelena_parcels_22091.parquet` | Published St. Helena Parish parcel layer (9,879 valid MultiPolygons, 2026 STAX roll attributes, GeoParquet 1.1.0 / ZSTD, 5.4 MiB) |
| `src/supplement_handlers/state/la_sthelena_ocr.py` | Tiled OCR pipeline for scanned deeds, plats, and survey sheets |
| `src/sthelena_plss/sthelena_cogo.py` | COGO traverse parser, Bowditch adjustment, SONRIS anchoring, queue claim/submit CLI, and overlap reconciliation |
| `src/sthelena_plss/sthelena_grid_fit.py` | Grid-fit, regularization, bowtie untwisting, despiking, and chronological carve/supersede engine |
| `src/sthelena_aliquot.py` | PLSS aliquot legal-description parser (`parse_head`, `chain_quarters`) |
| `src/sthelena_legal_extract.py` | LLM-assisted extraction of legal descriptions and citations |
| `src/taxroll_fetch.py` | 2026 STAX certified tax roll fetcher and PDF/roll parser |
| `src/sthelena_stax_full_table.py` | Full county fabric builder combining digitized parcels, roll legals, and section locators |
| `tools/load_dotd_*.py` | Loaders for Louisiana DOTD benchmarks, control-section routes, LRS routes, and open-data layers |
| `tools/load_unzipped_partitions.py` | Loader for extracted partition packet images |
| `tools/taxroll_helper.py`, `tools/taxroll_v2_helper.py` | Tax-roll account matching and submission helpers |
| `tools/unanchored_helper.py` | Candidate puzzle-fit and landmark-anchoring helper for unanchored tracts |
| `tools/extract_ledger.py`, `tools/build_skip_docs.py` | Skip-ledger extraction and documentation generator |
| `docs/DECISIONS.md` | Policy decisions for handling DOTD right-of-way and ambiguous records |
| `tests/` | Unit tests for COGO/carve logic and the OCR supplementer |

## Environment variables

Internal database hosts and local filesystem paths have been replaced with environment variables:

```bash
export PGHOST=localhost
export PGPORT=5432
export PGUSER=postgres
export PGDATABASE=landstats
export STHELENA_PAGE_DIR=./data/pages
export STHELENA_ROLL_PATH=./data/legal.txt
export STHELENA_PARTITIONS_DIR=./data/partitions
export LITELLM_BASE=http://localhost:8000/v1
export LITELLM_API_KEY=...
```

Some modules in `src/supplement_handlers/` expect surrounding package utilities and a PostgreSQL/PostGIS database configured with the tables referenced above when executed end-to-end.

## Tests

```bash
pip install -r requirements.txt
pytest tests/test_sthelena_cogo.py
```

## License

Creative Commons Attribution-**NonCommercial** 4.0 International ([CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/)) — see [LICENSE](LICENSE). For commercial licensing, contact [hello@landstats.com](mailto:hello@landstats.com).
