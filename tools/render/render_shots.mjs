#!/usr/bin/env node
/*
 * SUB-37 headless render QA harness.
 *
 * Renders a Subway Builder map pack (config.json + <CODE>.pmtiles +
 * roads/runways geojson, exactly what a Railyard install ships) with
 * maplibre-gl in headless Chromium, at the fixed locations of a golden
 * shot list, side by side with a reference basemap, and saves:
 *
 *     <id>_z<z>.png        composite: pack render | reference, with header
 *     <id>_z<z>_pack.png   pack render only (the build-diff input)
 *     <id>_z<z>_ref.png    reference only
 *     report.json          run parameters, per-shot timings, anchors
 *
 * With --baseline <dir> it pixel-diffs every _pack.png against the same
 * file in a previous run's directory and exits 1 when any shot changed
 * by more than --max-diff (fraction of pixels, default 0.1%), so visual
 * regressions fail loudly before any human looks.
 *
 * Tiles, labels, roads and the page are served by serve_pack.py (spawned
 * here) on 127.0.0.1. It reuses the SUB-18 pmtiles reader, so no pmtiles
 * JS protocol and no glyph server are involved.
 *
 * Run from anywhere; paths resolve from this file's location:
 *
 *   node tools/render/render_shots.mjs \
 *       --pack-dir cities/bogota/build/BOG \
 *       --shots cities/bogota/qa/shot_list.yml
 *
 * On the build machine the server runs in the depot env:
 *
 *   RENDER_PYTHON="conda run --no-capture-output -n depot python" \
 *       node tools/render/render_shots.mjs --pack-dir ... --shots ...
 *
 * Options:
 *   --pack-dir DIR    pack directory (config.json + <CODE>.pmtiles)   required
 *   --shots PATH      shot list yml                                   required
 *   --out DIR         output directory (default <pack-dir>/qa/shots)
 *   --ref NAME        satellite | osm | none (default: the list's pack_ref)
 *   --only IDS        comma-separated shot ids to render
 *   --scale N         deviceScaleFactor for retina-sharp captures (default 1)
 *   --baseline DIR    previous run to pixel-diff against
 *   --max-diff F      diff ratio that fails the run (default 0.001)
 */

import { spawn } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import yaml from "js-yaml";
import puppeteer from "puppeteer";
import pixelmatch from "pixelmatch";
import { PNG } from "pngjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, "..", "..");

function parseArgs(argv) {
  const args = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (!a.startsWith("--")) continue;
    const key = a.slice(2);
    const next = argv[i + 1];
    if (next === undefined || next.startsWith("--")) {
      args[key] = true;
    } else {
      args[key] = next;
      i++;
    }
  }
  return args;
}

function die(msg) {
  console.error("\n!!! " + msg + "\n");
  process.exit(2);
}

function startServer(packDir) {
  const pyCmd = (process.env.RENDER_PYTHON || "python3").split(/\s+/);
  const server = spawn(pyCmd[0],
    [...pyCmd.slice(1), path.join(HERE, "serve_pack.py"),
     "--pack-dir", packDir],
    { cwd: REPO, stdio: ["ignore", "pipe", "pipe"] });
  return new Promise((resolve, reject) => {
    let out = "", err = "", settled = false;
    const finish = () => {
      if (settled) return;
      const m = out.match(/^LISTENING (\d+)$/m);
      if (!m) return;
      settled = true;
      clearTimeout(timer);
      resolve({ server, port: Number(m[1]),
                roads: /^ROADS yes$/m.test(out),
                runways: /^RUNWAYS yes$/m.test(out) });
    };
    const timer = setTimeout(() => {
      settled = true;
      server.kill();
      reject(new Error("serve_pack.py did not report LISTENING within 30s\n"
                       + out + err));
    }, 30000);
    server.stdout.on("data", chunk => {
      out += chunk.toString();
      // LISTENING arrives first, ROADS/RUNWAYS right after; wait for all
      // three so the page setup never races the server's own probe.
      if (/^LISTENING /m.test(out) && /^ROADS /m.test(out)
          && /^RUNWAYS /m.test(out)) finish();
    });
    server.stderr.on("data", chunk => { err += chunk.toString(); });
    server.on("exit", code => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      reject(new Error(`serve_pack.py exited with ${code}\n${out}${err}`));
    });
  });
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args["pack-dir"] || !args.shots) {
    die("usage: render_shots.mjs --pack-dir <dir> --shots <shot_list.yml>\n" +
        "          [--out <dir>] [--ref satellite|osm|none] [--only id,id]\n" +
        "          [--scale 1] [--baseline <dir>] [--max-diff 0.001]");
  }
  const packDir = path.resolve(args["pack-dir"]);
  let cfg;
  try {
    cfg = JSON.parse(readFileSync(path.join(packDir, "config.json"), "utf8"));
  } catch (e) {
    die("cannot read " + path.join(packDir, "config.json") + ": " + e.message);
  }
  let shotList;
  try {
    shotList = yaml.load(readFileSync(path.resolve(args.shots), "utf8"));
  } catch (e) {
    die("cannot read shot list " + args.shots + ": " + e.message);
  }
  let shots = shotList.shots || [];
  if (!shots.length) die("shot list " + args.shots + " has no shots");
  if (args.only) {
    const keep = new Set(String(args.only).split(",").map(s => s.trim()));
    shots = shots.filter(s => keep.has(s.id));
    if (!shots.length) die("--only matched no shot ids");
  }
  const ref = args.ref || shotList.pack_ref || "satellite";
  if (!["satellite", "osm", "none"].includes(ref)) {
    die("--ref must be satellite, osm or none (got " + ref + ")");
  }
  const outDir = path.resolve(args.out || path.join(packDir, "qa", "shots"));
  mkdirSync(outDir, { recursive: true });

  const { server, port, roads, runways } = await startServer(packDir);

  const browser = await puppeteer.launch({
    headless: true,
    args: ["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"],
  });
  const results = [];
  let failed = false;
  try {
    const page = await browser.newPage();
    const scale = Number(args.scale || 1);
    await page.setViewport({ width: 1760, height: 700, deviceScaleFactor: scale });
    page.on("pageerror", e => console.error("  [page error] " + e.message));
    page.on("console", async m => {
      if (m.type() !== "error") return;
      let text = m.text();
      if (/JSHandle/.test(text)) {
        // console.error(obj...) arrives as handles; resolve them for the message
        const parts = [];
        for (const a of m.args()) {
          try { parts.push(String(await a.jsonValue())); }
          catch { parts.push("<unserializable>"); }
        }
        text = parts.join(" ");
      }
      console.error("  [console] " + text);
    });
    const url = `http://127.0.0.1:${port}/page?ref=${ref}` +
      `&roads=${roads ? 1 : 0}&runways=${runways ? 1 : 0}`;
    await page.goto(url, { waitUntil: "networkidle0", timeout: 60000 });
    await page.evaluate(() => window.mapsReady);
    await page.evaluate(
      (p, r) => window.setCaps(p, r),
      `${cfg.code} pack render (v${cfg.version})`,
      ref === "satellite" ? "Esri World Imagery"
      : ref === "osm" ? "OpenStreetMap raster" : "");

    console.log(`rendering ${shots.reduce((n, s) => n + s.zooms.length, 0)} ` +
      `capture(s) over ${shots.length} shot(s) -> ${outDir}`);
    for (const shot of shots) {
      for (const z of shot.zooms) {
        const t0 = Date.now();
        const state = await page.evaluate(
          (c, z) => window.renderShot(c, z), shot.center, z);
        await page.evaluate(
          (id, zz, c) => window.setBar(id, zz, c.join(", ")),
          shot.id, z, shot.center);
        const base = `${shot.id}_z${z}`;
        const packEl = await page.$("#pack");
        await packEl.screenshot({ path: path.join(outDir, base + "_pack.png") });
        if (ref !== "none") {
          const refEl = await page.$("#ref");
          await refEl.screenshot({ path: path.join(outDir, base + "_ref.png") });
        }
        await page.screenshot({
          path: path.join(outDir, base + ".png"), fullPage: true });
        const ms = Date.now() - t0;
        const settled = state.packIdle && (ref === "none" || state.refIdle);
        if (!settled) {
          console.warn(`  WARN ${base}: maps not fully idle at capture ` +
            `(pack=${state.packIdle} ref=${state.refIdle})`);
        }
        results.push({ id: shot.id, zoom: z, center: shot.center,
                      verifies: shot.verifies || "", file: base + ".png",
                      ms, settled });
        console.log(`  ${base}.png  ${ms} ms${settled ? "" : "  [WARN not idle]"}`);
      }
    }
  } finally {
    await browser.close().catch(() => {});
    server.kill();
  }

  const report = {
    pack: { code: cfg.code, name: cfg.name, version: cfg.version },
    reference: ref,
    shotsFile: path.resolve(args.shots),
    anchors: shotList.anchors || {},
    generated: new Date().toISOString(),
    shots: results,
  };

  if (args.baseline) {
    const baselineDir = path.resolve(args.baseline);
    const maxDiff = Number(args["max-diff"] || 0.001);
    const diff = [];
    for (const r of results) {
      const base = path.join(outDir, `${r.id}_z${r.zoom}_pack.png`);
      const prev = path.join(baselineDir, `${r.id}_z${r.zoom}_pack.png`);
      if (!existsSync(prev)) {
        diff.push({ ...r, baseline: "missing" });
        continue;
      }
      const A = PNG.sync.read(readFileSync(base));
      const B = PNG.sync.read(readFileSync(prev));
      if (A.width !== B.width || A.height !== B.height) {
        diff.push({ ...r, ratio: 1, note: "size changed" });
        failed = true;
        continue;
      }
      const out = new PNG({ width: A.width, height: A.height });
      const n = pixelmatch(A.data, B.data, out.data, A.width, A.height,
                           { threshold: 0.1 });
      const ratio = n / (A.width * A.height);
      if (ratio > maxDiff) {
        writeFileSync(
          path.join(outDir, `${r.id}_z${r.zoom}_diff.png`), PNG.sync.write(out));
        failed = true;
      }
      diff.push({ ...r, ratio, changed: ratio > maxDiff });
    }
    report.diff = { baseline: baselineDir, maxDiff, results: diff };
    console.log(failed
      ? "DIFF: captures changed beyond " + (maxDiff * 100).toFixed(2) + "%"
      : "DIFF: all captures match the baseline within " +
        (maxDiff * 100).toFixed(2) + "%");
  }

  writeFileSync(path.join(outDir, "report.json"), JSON.stringify(report, null, 2));
  console.log("report: " + path.join(outDir, "report.json"));
  process.exitCode = failed ? 1 : 0;
}

main().catch(e => { console.error(String(e)); process.exit(2); });
