// quipclipper-web: the set editor's model (M28). No DOM and no requests: plain functions
// over a hosted set's LeadStinger manifest, so tests can run them (node) and compare them
// with the CLI's copy, src/quipclipper/setedit.py (web/backend/tests/test_setgrid_js.py).
//
// A set keeps its tiles in one list in reading order; `rows` (pads per grid row) and
// `blanks` ([row, slot] of each blank slot) give the grid's shape and `columns` the row
// size new tiles fill: LeadStinger's src/rows.rs, ported rule for rule (derive, put, take,
// arrange). Every operation returns a new manifest and changes only the fields it is
// about; every other field, unknown ones included, goes back as it came (D-155). Two
// exceptions: an action tile's `targets` name tiles by their place, so a change of order
// renumbers them (and drops a target whose tile was removed; a target in another hosted set
// names it by id, `hosted_set` and `hosted_tile`, and stays as it is), and a trim start moved
// into a `vamp` cuts it there (trimVamp).
(function (root) {
  "use strict";

  // LeadStinger's tile colours (TileColor), in the order it hands them to new tiles (gray
  // never), with the fills its default theme paints them (theme.rs tile_fill).
  const COLORS = ["red", "orange", "yellow", "lime", "green", "mint", "teal", "cyan", "blue",
    "indigo", "purple", "pink", "rose", "crimson", "brown", "gray"];
  const COLOR_FILL = {
    blue: "#5684D6", cyan: "#5EAAD6", teal: "#50BEA8", green: "#68BA62", lime: "#A8C44C",
    yellow: "#DEC448", orange: "#E6983E", red: "#DE6848", crimson: "#D6526E", pink: "#C456A8",
    purple: "#9662CE", indigo: "#6E68D6", gray: "#8296AA", brown: "#B28C6E", mint: "#78AA8C",
    rose: "#BE7896",
  };
  const DEFAULT_COLUMNS = 5;
  const MAX_SLOT = 256;
  const ROW_BAND = 10;  // px: the band above the first row and below the last that takes a drop
  const GAIN_DB_MAX = 24;
  const FADE_MAX = 10;
  const EMOJI_MAX_CHARS = 24;
  const VAMP_MIN = 0.05;  // seconds: LeadStinger drops a shorter vamp when it reads the set
  // What an action pad does to its targets (LeadStinger's ActionKind, in its menu's order).
  const ACTION_KINDS = ["play", "fade", "stop", "pause", "play_on"];
  const ACTION_FADE = 3, ACTION_FADE_MAX = 60, OFFSET_MAX = 3600;  // seconds
  // The pictures LeadStinger opens, and how it draws one, each with its default first.
  const PICTURE_EXTS = ["png", "jpg", "jpeg", "gif", "webp", "bmp"];
  const PICTURE_LAYERS = ["underlay", "overlay"], PICTURE_FITS = ["fill", "fit"], PICTURE_OPACITY = 0.35;
  // A tile's subtitles (its `cues`), LeadStinger's limits: it cuts or drops what is past them.
  const LINES_MAX = 2000, LINE_CHARS = 500, LINE_WORDS = 200, WORD_CHARS = 64, WORD_MIN = 0.02;
  const FIELDS = ["title", "emoji", "color", "trim_start", "trim_end", "volume", "muted",
    "gain_db", "fade_in", "fade_out", "loop", "hold", "pausable", "one_shot", "vamp",
    "picture", "picture_layer", "picture_fit", "picture_opacity"];

  class EditError extends Error {}

  // --- the slot grid (rows.rs) ---------------------------------------------------------
  // A grid is an array of rows, each an array of slots: a tile's index or null (blank).

  function derive(rows, blanks, n, columns) {
    const cols = Math.max(columns | 0, 1);
    const out = [];
    let next = 0;
    rows.forEach((k0, r) => {
      const k = Math.min(k0 | 0, n - next);
      if (k <= 0) return;
      const here = [...new Set(blanks.filter((b) => (b[0] | 0) === r).map((b) => b[1] | 0))]
        .sort((a, b) => a - b);
      const row = [];
      let pads = 0, b = 0;
      while (pads < k) {
        if (b < here.length && here[b] === row.length) { row.push(null); b++; }
        else { row.push(next++); pads++; }
      }
      for (; b < here.length; b++) row.push(null);
      out.push(row);
    });
    const rest = [];
    for (let i = next; i < n; i++) rest.push(i);
    put(out, { kind: "append" }, rest, cols);
    return out;
  }

  function put(grid, place, items, columns) {
    if (!items.length) return;
    const cols = Math.max(columns | 0, 1);
    const { kind } = place;
    if (kind === "append") {
      items = items.slice();
      if (grid.length) {
        const last = grid[grid.length - 1];
        while (last.length < cols && items.length) last.push(items.shift());
      }
      while (items.length) grid.push(items.splice(0, cols));
      return;
    }
    if (kind === "gap") {
      const { row } = place;
      if (row < grid.length) {
        const at = Math.min(place.at, grid[row].length);
        grid[row].splice(at, 0, ...items);
      } else grid.push(items.slice());
      return;
    }
    if (kind === "slot") {
      const { row, at } = place;
      if (row < grid.length && at < grid[row].length && grid[row][at] === null) {
        grid[row][at] = items[0];
        grid[row].splice(at + 1, 0, ...items.slice(1));
        return;
      }
      if (row < grid.length && at > grid[row].length && at < MAX_SLOT) {
        while (grid[row].length < at) grid[row].push(null);
        grid[row].push(...items);
        return;
      }
      put(grid, { kind: "gap", row, at }, items, cols);
      return;
    }
    if (kind === "row") {
      grid.splice(Math.min(place.row, grid.length), 0, items.slice());
      return;
    }
    throw new EditError(`unknown place ${kind}`);
  }

  function find(grid, item) {
    for (let r = 0; r < grid.length; r++) {
      const s = grid[r].indexOf(item);
      if (s >= 0) return [r, s];
    }
    return null;
  }

  function take(grid, item) {
    const at = find(grid, item);
    if (at) grid[at[0]].splice(at[1], 1);
    return at;
  }

  function columnsOf(set) {
    const c = set.columns;
    return typeof c === "number" && Number.isFinite(c) ? Math.min(Math.max(Math.trunc(c), 1), 12)
      : DEFAULT_COLUMNS;
  }

  function gridOf(set) {
    const tiles = set.tiles || [];
    return derive(set.rows || [], set.blanks || [], tiles.length, columnsOf(set));
  }

  function arrange(set, grid, keep = null) {
    const tiles = set.tiles || [];
    const kept = grid.filter((row) => row.some((s) => s !== null));
    grid.splice(0, grid.length, ...kept);
    const order = [], named = new Set(), rows = [], blanks = [];
    grid.forEach((row, r) => {
      let pads = 0;
      row.forEach((slot, s) => {
        if (slot !== null && !named.has(slot) && slot >= 0 && slot < tiles.length) {
          order.push(slot); named.add(slot); pads++;
        } else blanks.push([r, s]);
      });
      rows.push(pads);
    });
    for (let i = 0; i < tiles.length; i++) {
      if (!named.has(i) && (keep === null || keep.has(i))) order.push(i);
    }
    const newOf = new Map(order.map((old, i) => [old, i]));
    set.tiles = order.map((i) => tiles[i]);
    renumberTargets(set.tiles, newOf);
    set.rows = rows;
    if (blanks.length) set.blanks = blanks; else delete set.blanks;
  }

  function renumberTargets(tiles, newOf) {
    for (const tile of tiles) {
      const action = tile && typeof tile === "object" ? tile.action : null;
      const targets = action && typeof action === "object" ? action.targets : null;
      if (!Array.isArray(targets)) continue;
      const kept = [];
      for (let t of targets) {
        if (t && typeof t === "object" && (t.set ?? 0) === 0 && Number.isInteger(t.tile)) {
          if (!newOf.has(t.tile)) continue;
          t = { ...t, tile: newOf.get(t.tile) };
        }
        kept.push(t);
      }
      action.targets = kept;
    }
  }

  // --- the operations --------------------------------------------------------------------

  function setOf(manifest) {
    const sets = manifest.sets;
    if (!Array.isArray(sets) || sets.length !== 1 || !sets[0] || typeof sets[0] !== "object") {
      throw new EditError("a hosted set's manifest holds exactly one set");
    }
    if (!Array.isArray(sets[0].tiles)) sets[0].tiles = [];
    return sets[0];
  }

  function tileIndex(set, i) {
    if (!Number.isInteger(i) || i < 0 || i >= set.tiles.length) {
      throw new EditError(`there is no tile ${i} (the set has ${set.tiles.length})`);
    }
    return i;
  }

  // To the millisecond, halves up: setedit.py rounds the same way.
  const round3 = (v) => {
    const r = Math.floor(v * 1000 + 0.5) / 1000;
    return Object.is(r, -0) ? 0 : r;
  };

  function num(value, lo, hi, name) {
    const v = typeof value === "number" ? value
      : typeof value === "string" && value.trim() !== "" ? Number(value) : NaN;
    if (!Number.isFinite(v)) throw new EditError(`${name} must be a number, not ${JSON.stringify(value)}`);
    return round3(Math.min(Math.max(v, lo), hi));
  }

  function bool(value, name) {
    if (typeof value === "boolean") return value;
    const s = typeof value === "string" ? value.toLowerCase() : null;
    if (["true", "on", "yes", "1"].includes(s)) return true;
    if (["false", "off", "no", "0", ""].includes(s)) return false;
    throw new EditError(`${name} must be on or off, not ${JSON.stringify(value)}`);
  }

  /** The pad options (LeadStinger's D-145): hold, pausable and one_shot override the old
   *  single mode; without them, the mode says which is on. */
  function pressOf(tile) {
    if (["hold", "pausable", "one_shot"].some((k) => tile[k] != null)) {
      return { hold: !!tile.hold, pausable: !!tile.pausable, one_shot: !!tile.one_shot };
    }
    const m = tile.mode;
    return { hold: m === "hold", pausable: m === "pause", one_shot: m === "restart" };
  }

  function setPress(tile, press) {
    for (const k of ["hold", "pausable", "one_shot"]) {
      if (press[k]) tile[k] = true; else delete tile[k];
    }
    tile.mode = press.hold ? "hold" : press.pausable ? "pause" : press.one_shot ? "restart" : "toggle";
  }

  const isNum = (v) => typeof v === "number" && Number.isFinite(v);

  /** The section that loops until it is let go: [start, end] seconds into the clip (or
   *  "start,end"), inside the trim and VAMP_MIN long, as LeadStinger takes it. null, empty
   *  or "off": no vamp. */
  function setVamp(tile, value) {
    if (value == null || value === "" || value === "off") { delete tile.vamp; return; }
    const pair = typeof value === "string" ? value.split(",") : value;
    if (!Array.isArray(pair) || pair.length !== 2) {
      throw new EditError(`vamp must be START,END in seconds (or off), not ${JSON.stringify(value)}`);
    }
    let [a, b] = pair.map((v) => num(v, 0, 1e7, "vamp"));
    // A trim may be finer than the millisecond these are rounded to: not out of it by that.
    const start = tile.trim_start || 0, end = tile.trim_end ?? null;
    if (start - 0.001 < a && a < start) a = start;
    if (end !== null && end < b && b < end + 0.001) b = end;
    if (b - a < VAMP_MIN || a < start || (end !== null && b > end)) {
      throw new EditError(`the vamp must lie inside the trim and last at least ${VAMP_MIN} s`);
    }
    tile.vamp = [a, b];
  }

  /** After the trim's start moved: LeadStinger drops a vamp that begins before it when it
   *  reads the set, so cut the vamp there, and take it out when too little is left. */
  function trimVamp(tile) {
    const { vamp } = tile, start = tile.trim_start || 0;
    if (!Array.isArray(vamp) || vamp.length !== 2 || !vamp.every(isNum) || vamp[0] >= start) return;
    if (vamp[1] - start >= VAMP_MIN) tile.vamp = [start, vamp[1]];
    else delete tile.vamp;
  }

  /** The picture on the pad, media/<sha256>.<ext>, and how it is drawn. LeadStinger writes
   *  the three settings with every picture and none without one. */
  function setPicture(tile, field, value) {
    if (field === "picture") {
      if (value == null || value === "" || value === "off") {
        for (const k of ["picture", "picture_layer", "picture_fit", "picture_opacity"]) delete tile[k];
        return;
      }
      if (!PICTURE_EXTS.includes(extOf(media(value, "picture")))) {
        throw new EditError(`a picture is a file of type ${PICTURE_EXTS.join(", ")}, not ${JSON.stringify(value)}`);
      }
      tile.picture = value;
      tile.picture_layer ??= PICTURE_LAYERS[0];
      tile.picture_fit ??= PICTURE_FITS[0];
      tile.picture_opacity ??= PICTURE_OPACITY;
      return;
    }
    if (!tile.picture) throw new EditError("the tile has no picture");
    if (field === "picture_opacity") { tile[field] = num(value, 0, 1, field); return; }
    const words = field === "picture_layer" ? PICTURE_LAYERS : PICTURE_FITS;
    if (!words.includes(value)) throw new EditError(`${field} must be ${words.join(" or ")}, not ${JSON.stringify(value)}`);
    tile[field] = value;
  }

  function setField(tile, field, value) {
    const orDelete = (k, v) => { if (v) tile[k] = v; else delete tile[k]; };
    switch (field) {
      case "title":
        tile.title = [...String(value ?? "").replace(/\n/g, " ")].slice(0, 200).join("");
        break;
      case "emoji":
        orDelete("emoji", [...String(value ?? "").replace(/\s+/g, "")].slice(0, EMOJI_MAX_CHARS).join(""));
        break;
      case "color":
        if (!COLORS.includes(value)) throw new EditError(`color must be one of ${COLORS.join(", ")}, not ${JSON.stringify(value)}`);
        tile.color = value;
        break;
      case "trim_start":
        orDelete("trim_start", num(value, 0, 1e7, field));
        break;
      case "trim_end":
        if (value == null || value === "" || value === "end") delete tile.trim_end;
        else tile.trim_end = num(value, 0, 1e7, field);
        break;
      case "volume":
        tile.volume = num(value, 0, 1, field);
        break;
      case "gain_db":
        orDelete("gain_db", num(value, -GAIN_DB_MAX, GAIN_DB_MAX, field));
        break;
      case "fade_in": case "fade_out":
        orDelete(field, num(value, 0, FADE_MAX, field));
        break;
      case "loop": case "muted":
        orDelete(field, bool(value, field));
        break;
      case "hold": case "pausable": case "one_shot": {
        const press = pressOf(tile);
        press[field] = bool(value, field);
        setPress(tile, press);
        break;
      }
      case "vamp":
        setVamp(tile, value);
        break;
      case "picture": case "picture_layer": case "picture_fit": case "picture_opacity":
        setPicture(tile, field, value);
        break;
      default:
        throw new EditError(`the editor doesn't change ${JSON.stringify(field)}; one of: ${FIELDS.join(", ")}`);
    }
    if (field === "trim_start" || field === "trim_end") {
      const start = tile.trim_start || 0;
      if (tile.trim_end != null && tile.trim_end <= start) throw new EditError("trim_end must be after trim_start");
    }
    if (field === "trim_start") trimVamp(tile);
  }

  /** A copy of the tile's list of objects `key`; an edit of one that isn't is refused. */
  function listed(tile, key, what) {
    const items = tile[key];
    if (items == null) return [];
    if (!Array.isArray(items) || !items.every((x) => x && typeof x === "object" && !Array.isArray(x))) {
      throw new EditError(`the tile's ${key} can't be read, so its ${what}s can't be edited here`);
    }
    return items.slice();
  }

  function nth(items, n, what) {
    if (!Number.isInteger(n) || n < 0 || n >= items.length) {
      throw new EditError(`there is no ${what} ${JSON.stringify(n)} (the tile has ${items.length})`);
    }
    return n;
  }

  const lower = (s) => String(s ?? "").replace(/[A-Z]/g, (c) => c.toLowerCase());

  /** A marker's name: some text no other marker of the tile has (LeadStinger finds a
   *  marker by its name, whatever its case). */
  function markerName(value, others) {
    const name = [...String(value).replace(/\n/g, " ").trim()].slice(0, 200).join("").trim();
    if (!name) throw new EditError("a marker's name can't be empty");
    if (others.some((m) => lower(m.name) === lower(name))) throw new EditError(`the tile has a marker “${name}” already`);
    return name;
  }

  /** Add, change or remove one of the tile's markers, kept in time order. */
  function editMarker(tile, op) {
    const markers = listed(tile, "markers", "marker");
    if (op.do === "add") {
      let { name } = op;
      if (name == null || name === "") {
        const taken = new Set(markers.map((m) => lower(m.name)));
        let n = markers.length + 1;
        while (taken.has(`marker ${n}`)) n++;
        name = `Marker ${n}`;
      }
      markers.push({ name: markerName(name, markers), at: num(op.at, 0, 1e7, "at") });
    } else if (op.do === "set" || op.do === "remove") {
      const n = nth(markers, op.marker, "marker");
      const [was] = markers.splice(n, 1);
      if (op.do === "set") {
        if (op.name == null && op.at == null) throw new EditError("a marker is changed by its at or its name");
        const now = { ...was };
        if (op.name != null) now.name = markerName(op.name, markers);
        if (op.at != null) now.at = num(op.at, 0, 1e7, "at");
        markers.splice(n, 0, now);
      }
    } else throw new EditError(`a marker is added, set or removed, not ${JSON.stringify(op.do)}`);
    const when = (m) => (isNum(m.at) ? m.at : Infinity);
    markers.sort((a, b) => (when(a) === when(b) ? 0 : when(a) - when(b)));
    if (markers.length) tile.markers = markers; else delete tile.markers;
  }

  const isObject = (v) => !!v && typeof v === "object" && !Array.isArray(v);

  // LeadStinger's white space and control characters, spelled out as in setedit.py.
  const SPACES = /[ \t\v\f\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/;
  const CONTROLS = /[\x00-\x1f\x7f-\x9f]/g;
  const wordsIn = (text) => text.split(/[ \n]/);

  /** A subtitle line's text as LeadStinger keeps it: its rows, each word apart by one space,
   *  no control characters. */
  function lineText(value) {
    if (typeof value !== "string") throw new EditError(`a subtitle line's text must be text, not ${JSON.stringify(value)}`);
    const text = value.split(/\r\n|\r|\n/)
      .map((row) => row.split(SPACES).map((w) => [...w.replace(CONTROLS, "")].slice(0, WORD_CHARS).join("")).filter(Boolean).join(" "))
      .filter(Boolean).join("\n");
    if (!text) throw new EditError("a subtitle line needs some text");
    if ([...text].length > LINE_CHARS || wordsIn(text).length > LINE_WORDS) {
      throw new EditError(`a subtitle line has at most ${LINE_CHARS} characters and ${LINE_WORDS} words`);
    }
    return text;
  }

  /** A copy of the line's word timings; none when it has none that can be read. */
  function timedWords(line) {
    const { words } = line;
    if (!Array.isArray(words) || !words.every((w) => isObject(w) && isNum(w.start) && isNum(w.end))) return [];
    return words.map((w) => ({ ...w }));
  }

  /** Before a line's first change, keep its timing as its source gave it: LeadStinger's Reset
   *  goes back to it, and a new copy from the source finds the line by it. */
  function keepSource(line) {
    if (line.source_timing != null || !isNum(line.start) || !isNum(line.end)) return;
    const words = timedWords(line);
    line.source_timing = { start: line.start, end: line.end, ...(words.length ? { words } : {}) };
  }

  /** Move the line whole to `at`, or its `start` or `end`. Its first and last words keep to
   *  the line's ends, and words placed here are marked so (`aligned`). */
  function retime(line, op) {
    const unread = "the line's times can't be read: give it a start and an end";
    const words = timedWords(line), last = words[words.length - 1];
    let { start, end } = line;
    if (op.at != null) {
      if (op.start != null || op.end != null) throw new EditError("a subtitle line is moved by its at, or by its start and end");
      if (!isNum(start) || !isNum(end)) throw new EditError(unread);
      const to = num(op.at, 0, 1e7, "at"), by = to - start;
      start = to;
      end = num(end + by, 0, 1e7, "at");
      for (const w of words) for (const k of ["start", "end"]) w[k] = num(w[k] + by, 0, 1e7, "at");
    } else {
      if (op.start != null) start = num(op.start, 0, 1e7, "start");
      if (op.end != null) end = num(op.end, 0, 1e7, "end");
      if (!isNum(start) || !isNum(end)) throw new EditError(unread);
      if (last && start !== line.start) words[0].start = start;
      if (last && end !== line.end) last.end = end;
    }
    if (start === line.start && end === line.end) return;
    if (end - start < WORD_MIN) throw new EditError("a subtitle line must end after it starts");
    if (last && op.at == null && Math.min(words[0].end - words[0].start, last.end - last.start) < WORD_MIN) {
      throw new EditError("the line's first or last word would have no time left: move the whole line, or time its words in LeadStinger");
    }
    keepSource(line);
    Object.assign(line, { start, end }, last ? { words, aligned: true } : {});
  }

  /** Give the line other text. The same number of words keep their times; otherwise the word
   *  timings go, and LeadStinger spreads the words over the line until they are timed. */
  function retext(line, value) {
    const text = lineText(value);
    if (text === line.text) return;
    keepSource(line);
    const typed = wordsIn(text), words = timedWords(line);
    if (words.length && words.length === typed.length) line.words = words.map((w, k) => ({ ...w, text: typed[k] }));
    else { delete line.words; delete line.aligned; }
    line.text = text;
    // A machine-made line someone retyped is theirs: a later transcription leaves it alone.
    if (line.machine != null && line.machine !== false) { delete line.machine; line.added = true; }
  }

  /** Where a new line of `words` words starting at `at` ends: about 0.3 s a word (0.8 to 6 s),
   *  or where the next line with room before it starts (LeadStinger's rule). */
  function lineEnd(lines, at, words) {
    const nexts = lines.map((x) => x.start).filter((s) => isNum(s) && s >= at + WORD_MIN * words);
    return num(Math.min(at + Math.min(Math.max(0.3 * words, 0.8), 6), ...nexts), 0, 1e7, "end");
  }

  /** Add, change or remove one of the tile's subtitle lines, kept in time order. */
  function editSubtitle(tile, op) {
    let lines = listed(tile, "cues", "subtitle line");
    if (op.do === "add") {
      if (lines.length >= LINES_MAX) throw new EditError(`a tile has at most ${LINES_MAX} subtitle lines`);
      const text = lineText(op.text), start = num(op.start, 0, 1e7, "start");
      const n = wordsIn(text).length;
      const end = op.end == null ? lineEnd(lines, start, n) : num(op.end, 0, 1e7, "end");
      if (end - start < WORD_MIN * n - 0.001) throw new EditError(`the line needs at least ${(WORD_MIN * n).toFixed(2)} s for its words`);
      // `added` keeps it when LeadStinger takes a new copy of the subtitles.
      lines.push({ start, end, text, added: true });
    } else if (op.do === "set" || op.do === "remove") {
      const n = nth(lines, op.line, "subtitle line");
      const line = { ...lines.splice(n, 1)[0] };
      if (op.do === "set") {
        const times = op.at != null || op.start != null || op.end != null;
        if (!times && op.text == null) throw new EditError("a subtitle line is changed by its text, start, end or at");
        if (times) retime(line, op);
        if (op.text != null) retext(line, op.text);
        lines.splice(n, 0, line);
      }
    } else if (op.do === "clear") {
      if (!lines.length) throw new EditError("the tile has no subtitles");
      lines = [];
    } else throw new EditError(`a subtitle line is added, set or removed, not ${JSON.stringify(op.do)}`);
    const when = (v) => (isNum(v) ? v : Infinity);
    const order = (a, b) => (when(a) === when(b) ? 0 : when(a) - when(b));
    lines.sort((a, b) => order(a.start, b.start) || order(a.end, b.end));
    if (lines.length) tile.cues = lines;
    else { delete tile.cues; delete tile.cues_source; }  // as LeadStinger: no lines, no source
  }

  function actionKind(value) {
    if (!ACTION_KINDS.includes(value)) throw new EditError(`an action is one of ${ACTION_KINDS.join(", ")}, not ${JSON.stringify(value)}`);
    return value;
  }

  const newAction = (kind) => ({ kind: actionKind(kind), fade: ACTION_FADE, targets: [] });

  /** The tile's action, or null; one that can't be read is refused. */
  function actionOf(tile) {
    const action = tile.action ?? null;
    if (action !== null && !isObject(action)) throw new EditError("the tile's action can't be read, so it can't be edited here");
    return action;
  }

  /** Change what an action pad does (kind, fade), make a pad without a clip one, or take its
   *  action off. LeadStinger takes no action on a tile that plays audio. */
  function editAction(tile, op) {
    let action = actionOf(tile);
    if (op.do === "remove") {
      if (!action) throw new EditError("the tile has no action");
      delete tile.action;
      return;
    }
    if (op.do !== "set") throw new EditError(`an action is set or removed, not ${JSON.stringify(op.do)}`);
    if (op.kind == null && op.fade == null) throw new EditError("an action is changed by its kind or its fade");
    if (!action) {
      if (tile.file) throw new EditError("the tile plays a clip: an action goes on a pad without one");
      action = newAction("fade");
    }
    action = { ...action };
    if (op.kind != null) action.kind = actionKind(op.kind);
    if (op.fade != null) action.fade = num(op.fade, 0, ACTION_FADE_MAX, "fade");
    tile.action = action;
  }

  /** The target `to` names, as the manifest keeps it: {tile} in this set, {} every tile of
   *  it, {hosted_set, hosted_tile} a tile of another hosted set (a link, setlinks.py), without
   *  hosted_tile every tile of that. */
  function targetTo(set, to) {
    if (!isObject(to)) throw new EditError(`a target is an object naming a tile or a set, not ${JSON.stringify(to)}`);
    const sid = to.hosted_set ?? null, tile = to.tile ?? null, there = to.hosted_tile ?? null;
    if (sid === null) return tile === null ? { set: 0 } : { set: 0, tile: tileIndex(set, tile) };
    if (typeof sid !== "string" || !/^[0-9a-f]{16}$/.test(sid)) {
      throw new EditError(`hosted_set must be a hosted set's id (16 hex characters), not ${JSON.stringify(sid)}`);
    }
    if (tile !== null) throw new EditError("a tile of another set is named by its hosted_id, not its place");
    if (there === null) return { set: 1, hosted_set: sid };
    if (typeof there !== "string" || !there) throw new EditError(`hosted_tile must be a tile's hosted_id, not ${JSON.stringify(there)}`);
    return { set: 1, hosted_set: sid, hosted_tile: there };
  }

  function setOffset(target, value) {
    const offset = num(value, 0, OFFSET_MAX, "offset");
    if (offset) target.offset = offset; else delete target.offset;
  }

  /** Add, change, move or remove one of the targets of the tile's action. */
  function editTarget(set, tile, op) {
    const action = actionOf(tile);
    if (!action) throw new EditError("the tile has no action to give targets");
    const targets = listed(action, "targets", "target");
    if (op.do === "add") {
      const target = targetTo(set, op.to);
      if (op.offset != null) setOffset(target, op.offset);
      targets.push(target);
    } else if (["set", "move", "remove"].includes(op.do)) {
      const n = nth(targets, op.target, "target");
      const target = { ...targets.splice(n, 1)[0] };
      if (op.do === "set") {
        if (op.offset == null) throw new EditError("a target is changed by its offset");
        setOffset(target, op.offset);
        targets.splice(n, 0, target);
      } else if (op.do === "move") {
        const at = index(op.at, "at");
        if (at > targets.length) throw new EditError(`there is no place ${at} (the tile has ${targets.length + 1} targets)`);
        targets.splice(at, 0, target);
      }
    } else throw new EditError(`a target is added, set, moved or removed, not ${JSON.stringify(op.do)}`);
    tile.action = { ...action, targets };
  }

  const clone = (v) => JSON.parse(JSON.stringify(v));

  function index(v, name) {
    if (!Number.isInteger(v) || v < 0) throw new EditError(`${name} must be a whole number from 0, not ${JSON.stringify(v)}`);
    return v;
  }

  function place(to) {
    if (!to || !["gap", "slot", "row"].includes(to.kind)) {
      throw new EditError("to must be a place: {kind: gap|slot|row, row, at}");
    }
    const out = { kind: to.kind, row: index(to.row, "row") };
    if (to.kind !== "row") out.at = index(to.at, "at");
    return out;
  }

  const extOf = (name) => name.slice(name.lastIndexOf(".") + 1);

  function media(v, name = "file") {
    if (typeof v !== "string" || !v.startsWith("media/")) {
      throw new EditError(`${name} must name media/<sha256>.<ext>, not ${JSON.stringify(v)}`);
    }
    return v;
  }

  /** `manifest` with one operation applied (a new copy). The operations are the CLI's
   *  (setedit.py apply): move, blank, unblank, remove, set, marker, subtitle, action, target,
   *  add, file, name. */
  function apply(manifest, op) {
    const m = clone(manifest);
    const s = setOf(m);
    switch (op.op) {
      case "move": {
        const i = tileIndex(s, op.tile);
        const grid = gridOf(s);
        take(grid, i);
        put(grid, place(op.to), [i], columnsOf(s));
        arrange(s, grid);
        break;
      }
      case "blank": {
        const grid = gridOf(s);
        const r = index(op.row, "row"), at = index(op.at, "at");
        if (r >= grid.length) throw new EditError(`there is no row ${r} (a row can't be all blanks)`);
        put(grid, { kind: "gap", row: r, at }, [null], 1);
        arrange(s, grid);
        break;
      }
      case "unblank": {
        const grid = gridOf(s);
        const r = index(op.row, "row"), at = index(op.at, "at");
        if (r >= grid.length || at >= grid[r].length || grid[r][at] !== null) {
          throw new EditError(`slot ${at} of row ${r} isn't blank`);
        }
        grid[r].splice(at, 1);
        arrange(s, grid);
        break;
      }
      case "remove": {
        const i = tileIndex(s, op.tile);
        const grid = gridOf(s);
        take(grid, i);
        const keep = new Set(s.tiles.map((_, k) => k).filter((k) => k !== i));
        arrange(s, grid, keep);
        break;
      }
      case "set":
        setField(s.tiles[tileIndex(s, op.tile)], op.field, op.value);
        break;
      case "marker":
        editMarker(s.tiles[tileIndex(s, op.tile)], op);
        break;
      case "subtitle":
        editSubtitle(s.tiles[tileIndex(s, op.tile)], op);
        break;
      case "action":
        editAction(s.tiles[tileIndex(s, op.tile)], op);
        break;
      case "target":
        editTarget(s, s.tiles[tileIndex(s, op.tile)], op);
        break;
      case "add": {
        const n = s.tiles.length;
        const acts = op.action != null;
        const tile = acts ? { file: "", action: newAction(op.action) } : { file: media(op.file) };
        const title = String(op.title || "").trim();
        if (title) tile.title = title.slice(0, 200);
        // As LeadStinger colours a new one: an action tile indigo, others TileColor::nth.
        tile.color = acts ? "indigo" : COLORS[n % (COLORS.length - 1)];
        const grid = gridOf(s);
        s.tiles.push(tile);
        put(grid, { kind: "append" }, [n], columnsOf(s));
        arrange(s, grid);
        break;
      }
      case "file":
        s.tiles[tileIndex(s, op.tile)].file = media(op.file);
        break;
      case "name": {
        const name = String(op.value || "").trim();
        if (name.length < 1 || name.length > 80) throw new EditError("a set's name is 1 to 80 characters");
        s.name = name;
        break;
      }
      default:
        throw new EditError(`unknown operation ${JSON.stringify(op.op)}`);
    }
    return m;
  }

  /** Where ⌘/Ctrl+arrow moves the tile at `index` (LeadStinger's row_move, D-116/D-143):
   *  Left and Right swap it with the slot beside it and cross into the next row's end or
   *  start; Up and Down take it to the same slot of the row above or below (filling a
   *  blank there), or past the first or last row into a new row of its own. null: it
   *  can't go that way. The place is for the grid with the tile taken out. */
  function rowMove(grid, i, key) {
    const at = find(grid, i);
    if (!at) return null;
    const [row, s] = at;
    const last = grid.length - 1, alone = grid[row].length === 1;
    switch (key) {
      case "ArrowLeft":
        if (s > 0) return { kind: "gap", row, at: s - 1 };
        if (row > 0) return { kind: "gap", row: row - 1, at: MAX_SLOT };
        return null;
      case "ArrowRight":
        if (s + 1 < grid[row].length) return { kind: "gap", row, at: s + 1 };
        if (row < last) return { kind: "gap", row: row + 1, at: 0 };
        return null;
      case "ArrowUp":
        if (row > 0) return { kind: "slot", row: row - 1, at: Math.min(s, grid[row - 1].length) };
        return alone ? null : { kind: "row", row: 0 };
      case "ArrowDown":
        if (row < last) return { kind: "slot", row: row + 1, at: Math.min(s, grid[row + 1].length) };
        return alone ? null : { kind: "row", row: grid.length };
      default:
        return null;
    }
  }

  /** A drop target in the grid as it is now ([row, slot] of a slot, or a new row) as the
   *  place `move` takes: the grid with the moved tile taken out, so a later slot in the
   *  tile's own row is one less. */
  function placeAfterTake(grid, i, target) {
    const from = find(grid, i);
    if (!from || target.kind === "row") return target;
    // Rows keep their numbers while the tile is out (rows.rs take); only its own row's
    // later slots move up one.
    const [fr, fs] = from;
    const at = target.row === fr && target.at > fs ? target.at - 1 : target.at;
    return { ...target, at };
  }

  /** Where a drop at (x, y) goes, as a target in the grid as it is now; null: nowhere. `rows`
   *  is the board as drawn: [{top, bottom, slots: [{left, right, blank}]}]. Between two rows
   *  (or just above the first, below the last) is a new row, a band widened by `slop` on each
   *  side; over a blank, that slot; over a pad, the gap on the nearer side of it; past a
   *  row's last slot, the row's end. Between two slots counts as over the nearer one. */
  function dropAt(rows, x, y, slop = 0) {
    const n = rows.length;
    for (let r = 0; r <= n && n; r++) {
      const top = r ? rows[r - 1].bottom : rows[0].top - ROW_BAND;
      const bottom = r < n ? rows[r].top : rows[n - 1].bottom + ROW_BAND;
      if (y >= top - slop && y <= bottom + slop) return { kind: "row", row: r };
    }
    const row = rows.findIndex((line) => y > line.top && y < line.bottom);
    if (row < 0) return null;
    const { slots } = rows[row];
    const away = (s) => Math.max(s.left - x, x - s.right, 0);
    let at = 0;
    slots.forEach((s, k) => { if (away(s) < away(slots[at])) at = k; });
    const s = slots[at];
    if (at === slots.length - 1 && x > s.right) return { kind: "gap", row, at: slots.length };
    if (s.blank) return { kind: "slot", row, at };
    return { kind: "gap", row, at: x > (s.left + s.right) / 2 ? at + 1 : at };
  }

  /** Whether dropping tile `i` on `target` (dropAt's) would leave it where it is. */
  function staysPut(grid, i, target) {
    const [row, at] = find(grid, i);
    if (target.kind === "row") return grid[row].length === 1 && (target.row === row || target.row === row + 1);
    return target.kind === "gap" && target.row === row && (target.at === at || target.at === at + 1);
  }

  /** The size a pad writes its title at: the largest of `sizes` (largest first) at which
   *  every word fits `room`, so it wraps between words and not inside one (LeadStinger's
   *  title_size, D-217); the smallest when none does, and then `breaks` says a word must.
   *  `measure(word, size)` is a word's width. A line may also turn after a hyphen. */
  function titleSize(title, room, sizes, measure) {
    const words = title.match(/[^\s-]+-*|-+/g) || [];
    const fits = (size) => words.every((w) => measure(w, size) <= room - 1);
    const size = sizes.find(fits);
    return size === undefined ? { size: sizes[sizes.length - 1], breaks: true } : { size, breaks: false };
  }

  /** The tile's audible span: [start, end] in seconds of the file (end null: its end). */
  function trimOf(tile) {
    const start = typeof tile.trim_start === "number" ? tile.trim_start : 0;
    const end = typeof tile.trim_end === "number" ? tile.trim_end : null;
    return [start, end];
  }

  /** The vamp a clip of `duration` seconds plays: its part inside the trim, or null when it
   *  has none or that part is too short (LeadStinger's vamp_range). */
  function vampOf(tile, duration) {
    const v = tile.vamp;
    if (!Array.isArray(v) || v.length !== 2 || !v.every(isNum)) return null;
    const [start, end0] = trimOf(tile);
    const end = Math.min(end0 ?? duration, duration);
    const [a, b] = v.map((x) => Math.min(Math.max(x, start), end));
    return b - a >= VAMP_MIN ? [a, b] : null;
  }

  /** The tile's picture as LeadStinger draws it: {name (in the set's media), layer, fit,
   *  opacity}, its defaults where a setting is missing or can't be read; null: none. */
  function pictureOf(tile) {
    const p = tile.picture;
    if (typeof p !== "string" || !p.startsWith("media/")) return null;
    const one = (v, words) => (words.includes(v) ? v : words[0]);
    const o = tile.picture_opacity;
    return { name: p.slice(6), layer: one(tile.picture_layer, PICTURE_LAYERS), fit: one(tile.picture_fit, PICTURE_FITS),
      opacity: isNum(o) ? Math.min(Math.max(o, 0), 1) : PICTURE_OPACITY };
  }

  /** Where in the clip playback is, `elapsed` seconds after it began at `from`, wrapping in
   *  the section `loop` ([start, end], or null). */
  function playPos(from, elapsed, loop) {
    const at = from + Math.max(elapsed, 0);
    return loop && at >= loop[1] ? loop[0] + ((at - loop[1]) % (loop[1] - loop[0])) : at;
  }

  /** What a tile's action does, as LeadStinger reads it: one of ACTION_KINDS (play_on also
   *  under its old names), fade when it says nothing; a word LeadStinger of this age doesn't
   *  have comes back as it is. null: no action (or one that can't be read). */
  function kindOf(tile) {
    if (!isObject(tile.action)) return null;
    const { kind } = tile.action;
    if (["release", "playon", "play-on"].includes(kind)) return "play_on";
    return kind ? String(kind) : "fade";
  }

  /** What an action tile acts on, one phrase per target, for the inspector. `links` is
   *  the server's report of the targets in other hosted sets (GET /api/sets/{id}). */
  function targetNames(tile, tiles, links) {
    const targets = tile && tile.action && Array.isArray(tile.action.targets) ? tile.action.targets : [];
    const quoted = (title) => (title ? `“${title}”` : "an untitled pad");
    return targets.map((t) => {
      if (!t || typeof t !== "object") return "a target that can't be read";
      if ((t.set ?? 0) === 0) {
        if (t.tile == null) return "every pad of this set";
        return tiles[t.tile] ? quoted(tiles[t.tile].title) : "a pad that isn't there";
      }
      if (typeof t.hosted_set !== "string") return "a set that isn't there";
      const tileId = t.hosted_tile ?? null;
      const link = (links || []).find((l) => l.hosted_set === t.hosted_set && l.hosted_tile === tileId);
      if (!link) return "a pad in another set";
      if (link.state === "set_gone") return "a set that is no longer on this server";
      if (link.state === "tile_gone") return `a pad that is no longer in the set “${link.set_name}”`;
      return tileId === null ? `every pad of the set “${link.set_name}”`
        : `${quoted(link.title)} in the set “${link.set_name}”`;
    });
  }

  const api = {
    COLORS, COLOR_FILL, FIELDS, DEFAULT_COLUMNS, GAIN_DB_MAX, FADE_MAX, VAMP_MIN, ACTION_KINDS, PICTURE_EXTS, EditError,
    derive, put, find, take, gridOf, columnsOf, arrange, apply, pressOf, rowMove,
    placeAfterTake, dropAt, staysPut, titleSize, trimOf, vampOf, pictureOf, playPos, lineEnd, wordsIn,
    targetNames, kindOf,
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.SetGrid = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
