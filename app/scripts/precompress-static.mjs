#!/usr/bin/env node
// Precompress .next/static for Caddy. Public files are opt-in for other servers.
// Share the worker budget between Brotli and single-threaded zstd processes.
import { execFile } from "node:child_process";
import { existsSync, readdirSync, readFileSync, statSync, unlinkSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { Worker, isMainThread, parentPort, workerData } from "node:worker_threads";
import { brotliCompressSync, constants as zlibConstants } from "node:zlib";

const execFileAsync = promisify(execFile);

const MIN_BYTES = 256;
const COMPRESSIBLE_EXTS = new Set([".js", ".mjs", ".css", ".svg", ".json", ".txt", ".xml", ".webmanifest", ".html"]);
const ZSTD_BIN = existsSync("/usr/bin/zstd") ? "/usr/bin/zstd" : "zstd";

if (!isMainThread) {
  const { files } = workerData;
  let totalRaw = 0;
  let totalBr = 0;
  let brWritten = 0;
  for (const filePath of files) {
    const raw = readFileSync(filePath);
    totalRaw += raw.length;
    const lgwin = raw.length > 262_144 ? 24 : 22;
    const buf = brotliCompressSync(raw, {
      params: {
        [zlibConstants.BROTLI_PARAM_QUALITY]: 11,
        [zlibConstants.BROTLI_PARAM_MODE]: zlibConstants.BROTLI_MODE_TEXT,
        [zlibConstants.BROTLI_PARAM_LGWIN]: lgwin,
        [zlibConstants.BROTLI_PARAM_SIZE_HINT]: raw.length,
      },
    });
    const outPath = `${filePath}.br`;
    if (buf.length < raw.length) {
      writeFileSync(outPath, buf);
      totalBr += buf.length;
      brWritten++;
    } else {
      if (existsSync(outPath)) unlinkSync(outPath);
      totalBr += raw.length;
    }
  }
  parentPort.postMessage({ totalRaw, totalBr, brWritten });
  process.exit(0);
}

function walk(dir, zstdAvailable, out = []) {
  if (!existsSync(dir)) return out;
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      walk(full, zstdAvailable, out);
    } else if (entry.isFile()) {
      const ext = path.extname(entry.name).toLowerCase();
      if (!COMPRESSIBLE_EXTS.has(ext)) continue;
      // A reused staging directory can hold older sidecars. Caddy still prefers
      // them when the file shrinks or an encoder is no longer installed.
      const compress = statSync(full).size >= MIN_BYTES;
      if (!compress && existsSync(full + ".br")) unlinkSync(full + ".br");
      if ((!compress || !zstdAvailable) && existsSync(full + ".zst")) unlinkSync(full + ".zst");
      if (compress) out.push(full);
    }
  }
  return out;
}

async function hasZstd() {
  try {
    await execFileAsync(ZSTD_BIN, ["--version"]);
    return true;
  } catch {
    return false;
  }
}

async function runBrotliWorkers(files, workers) {
  // Sort largest first so round-robin sharding balances work evenly across workers
  const sized = files.map((f) => ({ f, sz: statSync(f).size })).sort((a, b) => b.sz - a.sz);
  const workerCount = Math.min(workers, sized.length);
  const buckets = Array.from({ length: workerCount }, () => []);
  sized.forEach((item, i) => buckets[i % workerCount].push(item.f));

  const scriptPath = fileURLToPath(import.meta.url);
  const results = await Promise.all(
    buckets.map(
      (bucket) =>
        new Promise((resolve, reject) => {
          const w = new Worker(scriptPath, { workerData: { files: bucket } });
          w.on("message", resolve);
          w.on("error", reject);
          w.on("exit", (code) => {
            if (code !== 0) reject(new Error(`brotli worker exited with code ${code}`));
          });
        }),
    ),
  );
  return results.reduce(
    (acc, r) => ({
      totalRaw: acc.totalRaw + r.totalRaw,
      totalBr: acc.totalBr + r.totalBr,
      brWritten: acc.brWritten + r.brWritten,
    }),
    { totalRaw: 0, totalBr: 0, brWritten: 0 },
  );
}

async function runZstdBatch(files, workers) {
  const sized = files.map((f) => ({ f, sz: statSync(f).size })).sort((a, b) => b.sz - a.sz);
  const procs = Math.min(workers, sized.length);
  const buckets = Array.from({ length: procs }, () => []);
  sized.forEach((item, i) => buckets[i % procs].push(item.f));
  await Promise.all(
    buckets.map((bucket) =>
      execFileAsync(ZSTD_BIN, ["--ultra", "-22", "--single-thread", "--quiet", "--force", "-k", ...bucket]),
    ),
  );
  let totalZst = 0;
  let zstWritten = 0;
  for (const file of files) {
    const rawSize = statSync(file).size;
    const zstPath = `${file}.zst`;
    const zstSize = existsSync(zstPath) ? statSync(zstPath).size : rawSize;
    if (zstSize < rawSize) {
      totalZst += zstSize;
      zstWritten++;
    } else {
      if (existsSync(zstPath)) unlinkSync(zstPath);
      totalZst += rawSize;
    }
  }
  return { totalZst, zstWritten };
}

async function main() {
  const appRoot = process.cwd();
  const includePublic = process.argv.includes("--include-public");
  const targets = [path.join(appRoot, ".next", "static")];
  if (includePublic) targets.push(path.join(appRoot, "public"));
  const zstdAvailable = await hasZstd();
  const files = targets.flatMap((dir) => walk(dir, zstdAvailable));
  if (files.length === 0) {
    console.log("[precompress-static] No compressible files found.");
    return;
  }

  const t0 = Date.now();

  const requested = Number(process.env.PLX_PRECOMPRESS_WORKERS ?? 16);
  if (!Number.isSafeInteger(requested) || requested < 1) {
    throw new Error("PLX_PRECOMPRESS_WORKERS must be a positive integer");
  }
  const workers = Math.min(os.availableParallelism(), requested);
  const zstdWorkers = zstdAvailable ? Math.floor(workers / 2) : 0;
  const [brStats, parallelZstd] = await Promise.all([
    runBrotliWorkers(files, workers - zstdWorkers),
    zstdWorkers ? runZstdBatch(files, zstdWorkers) : null,
  ]);
  const zstStats = parallelZstd ?? (zstdAvailable
    ? await runZstdBatch(files, 1)
    : { totalZst: 0, zstWritten: 0 });

  const elapsed = ((Date.now() - t0) / 1000).toFixed(2);
  const pct = (n) => ((1 - n / brStats.totalRaw) * 100).toFixed(1);
  const zstSummary = zstdAvailable
    ? ` | zst-22: ${zstStats.totalZst.toLocaleString()} B (-${pct(zstStats.totalZst)}%, ${zstStats.zstWritten} files)`
    : " | zstd unavailable (skipped)";
  console.log(
    `[precompress-static] ${files.length} files (${brStats.totalRaw.toLocaleString()} B raw) in ${elapsed}s | br-11: ${brStats.totalBr.toLocaleString()} B (-${pct(brStats.totalBr)}%, ${brStats.brWritten} files)${zstSummary}`,
  );
}

main().catch((err) => {
  console.error("[precompress-static] failed:", err);
  process.exit(1);
});
