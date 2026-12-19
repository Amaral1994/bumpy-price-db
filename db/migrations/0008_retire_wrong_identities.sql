-- Remove 15 instruments whose composite FIGI named the wrong security.
--
-- `micCode` does not restrict OpenFIGI to the venue, and the universe generator kept
-- `data[0]`, so these rows were keyed on a same-ticker listing elsewhere. Eleven name a
-- different *company* -- `BA` on XLON held **Boeing's** FIGI while Yahoo's `BA.L` served
-- genuine BAE Systems prices -- three hold the XL/E1 multilateral composite instead of
-- the London line, and one (SYY) holds a superseded Sysco entity.
--
  -- SYY   Sysco Corporation              BBG000BTVJ25 was (not a candidate for this venue)
  -- ADM   Admiral Group                  BBG000N7QPZ6 was ARCHER-DANIELS-MIDLAND CO
  -- ALFA  Alfa Financial Software        BBG000FVT351 was ALFA LAVAL AB
  -- ASC   ASOS                           BBG000CG5TY4 was ABG SUNDAL COLLIER HOLDING
  -- ATG   Auction Technology Group       BBG000RW6M40 was ATM GRUPA SA
  -- BA    BAE Systems                    BBG000N9VPV0 was BOEING CO/THE
  -- EWG   Eurowag                        BBG003P7WFC8 was ISHARES MSCI GERMANY ETF
  -- FSG   Foresight Group                BBG000J2RZ16 was FABRYKA SPRZETU I NARZEDZI
  -- GEN   Genuit Group                   BBG000JG0636 was GENMAB A/S
  -- ROSE  Rosebank Industries            BBG000RHC0W3 was ROSE PETROLEUM PLC
  -- SHC   Shaftesbury Capital            BBG000BM9BB2 was AMUND CAC 40 DAILY -1X INVER
  -- TRN   Trainline                      BBG000JFYN07 was TERNA SPA
  -- CVSG  CVS Group                      BBG000PZMZR3 was CVS GROUP PLC
  -- FRES  Fresnillo plc                  BBG000V9WJ53 was FRESNILLO PLC
  -- PPH   PPHE Hotel Group               BBG000PZFGX6 was PPHE HOTEL GROUP LTD
--
-- The prices were always right; the key was not. Rule 4 exists so a licensed provider can
-- be swapped in without re-deriving instrument ids, and against these rows that swap would
-- have fetched the wrong company's data. `share_class_figi` also linked them to the wrong
-- issuer's cross-listings.
--
-- **Deleted, not deactivated.** 0005 deactivated dead listings because those instruments
-- genuinely exist and simply cannot be priced; these are replaced by a corrected row with
-- the same (symbol, mic), and `instruments_symbol_mic_key` does not consider `is_active`,
-- so the old row blocks the new one outright. Keeping a wrong-identity row would also
-- leave another company's FIGI in a table whose whole purpose is identity.
--
-- Every dependent table (daily_prices, intraday_bars, latest_quote, corporate_actions,
-- data_flags) is `on delete cascade`, so the hot slice goes with them and is reloaded
-- from R2 under the corrected slugs. R2 still holds the old prefixes; they are deleted
-- separately, after this lands.
--
-- `slug` is immutable (rule 4) precisely so R2 paths stay valid, and nothing here weakens
-- that: these slugs are not being *changed*, they are being retired as wrong, and the
-- corrected instruments arrive as new rows with their own freshly written history. Doing
-- it at 15 rows and 4 MB is the cheapest this will ever be.

delete from instruments
 where slug in (
    'bbg000btvj25-xnys',
    'bbg000n7qpz6-xlon',
    'bbg000fvt351-xlon',
    'bbg000cg5ty4-xlon',
    'bbg000rw6m40-xlon',
    'bbg000n9vpv0-xlon',
    'bbg003p7wfc8-xlon',
    'bbg000j2rz16-xlon',
    'bbg000jg0636-xlon',
    'bbg000rhc0w3-xlon',
    'bbg000bm9bb2-xlon',
    'bbg000jfyn07-xlon',
    'bbg000pzmzr3-xlon',
    'bbg000v9wj53-xlon',
    'bbg000pzfgx6-xlon'
 );
