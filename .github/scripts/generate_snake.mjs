#!/usr/bin/env node
/**
 * Generate light & dark GitHub contribution snake SVGs (`github-snake.svg` and
 * `github-snake-dark.svg`) including both public and private profile
 * contributions without requiring GH_PAT when profile private contributions
 * are enabled.
 */

import fs from "node:fs";
import path from "node:path";
import { parseArgs } from "node:util";
import { generateSnakeAnimation } from "generate-snake-animation";

const USER_AGENT = "sridhantDalai-dashboard-sync/1.0";

const GRAPHQL_CALENDAR_QUERY = /* GraphQL */ `
  query ($login: String!) {
    user(login: $login) {
      contributionsCollection {
        contributionCalendar {
          totalContributions
          weeks {
            contributionDays {
              contributionCount
              contributionLevel
              weekday
              date
            }
          }
        }
      }
    }
  }
`;

const LEVEL_NAMES = [
  "NONE",
  "FIRST_QUARTILE",
  "SECOND_QUARTILE",
  "THIRD_QUARTILE",
  "FOURTH_QUARTILE",
];

const SNAKE_SPECS = [
  {
    filename: "github-snake.svg",
    drawOptions: {
      sizeDotBorderRadius: 2,
      sizeCell: 16,
      sizeDot: 12,
      colorBackground: "#ffffff",
      colorDotBorder: "#1b1f230a",
      colorEmpty: "#ebedf0",
      colorDots: ["#ebedf0", "#9be9a8", "#40c463", "#30a14e", "#216e39"],
      colorSnake: "#6366f1",
    },
  },
  {
    filename: "github-snake-dark.svg",
    drawOptions: {
      sizeDotBorderRadius: 2,
      sizeCell: 16,
      sizeDot: 12,
      colorBackground: "#0c1116",
      colorDotBorder: "#1b1f230a",
      colorEmpty: "#161b22",
      colorDots: ["#161b22", "#0e4429", "#006d32", "#26a641", "#39d353"],
      colorSnake: "#7aa2f7",
    },
  },
];

function extractAttr(tag, name) {
  const match = tag.match(new RegExp(`\\b${name}="([^"]*)"`));
  return match ? match[1] : null;
}

async function fetchHtmlCalendar(username) {
  const url = `https://github.com/users/${encodeURIComponent(username)}/contributions`;
  const res = await fetch(url, {
    headers: { "User-Agent": USER_AGENT },
  });
  if (!res.ok) {
    throw new Error(`Contributions HTML HTTP ${res.status}: ${res.statusText}`);
  }
  const html = await res.text();

  const countsById = new Map();
  const tooltipRe =
    /<tool-tip[^>]*for="(contribution-day-component-\d+-\d+)"[^>]*>([^<]+)<\/tool-tip>/g;
  for (const m of html.matchAll(tooltipRe)) {
    const countMatch = m[2].match(/(\d+)\s+contribution/);
    countsById.set(m[1], countMatch ? Number(countMatch[1]) : 0);
  }

  const levelFallback = [0, 1, 3, 6, 10];
  const parsedCells = [];
  const tdRe = /<td\b[^>]*\bContributionCalendar-day\b[^>]*>/g;

  for (const [td] of html.matchAll(tdRe)) {
    const date = extractAttr(td, "data-date");
    const levelStr = extractAttr(td, "data-level");
    if (!date || levelStr === null) continue;

    const id = extractAttr(td, "id");
    const ixStr = extractAttr(td, "data-ix");
    const level = Math.min(4, Math.max(0, Number(levelStr) || 0));

    let count = id && countsById.has(id) ? countsById.get(id) : levelFallback[level];
    if (level > 0 && count === 0) count = level;

    const weekday = new Date(`${date}T00:00:00Z`).getUTCDay();
    parsedCells.push({
      date,
      level,
      count,
      weekday,
      ix: ixStr !== null ? Number(ixStr) : null,
    });
  }

  if (parsedCells.length === 0) {
    throw new Error("No contribution cells found in public contributions HTML");
  }

  parsedCells.sort((a, b) => a.date.localeCompare(b.date));
  const originMs = Date.parse(`${parsedCells[0].date}T00:00:00Z`);
  const weeksMap = new Map();

  for (const cell of parsedCells) {
    const weekIdx =
      cell.ix !== null && Number.isFinite(cell.ix)
        ? cell.ix
        : Math.floor((Date.parse(`${cell.date}T00:00:00Z`) - originMs) / 86400000 / 7);

    if (!weeksMap.has(weekIdx)) weeksMap.set(weekIdx, []);
    weeksMap.get(weekIdx).push({
      contributionCount: cell.count,
      contributionLevel: LEVEL_NAMES[cell.level],
      weekday: cell.weekday,
      date: cell.date,
    });
  }

  const weeks = Array.from(weeksMap.keys())
    .sort((a, b) => a - b)
    .map((wx) => ({
      contributionDays: weeksMap.get(wx).sort((a, b) => a.weekday - b.weekday),
    }));

  const bannerMatch = html.match(/([\d,]+)\s+contributions?\s+in/);
  const sumCounts = parsedCells.reduce((acc, c) => acc + c.count, 0);
  const totalContributions = bannerMatch
    ? Number(bannerMatch[1].replace(/,/g, ""))
    : sumCounts;
  const activeDays = parsedCells.filter((c) => c.level > 0).length;

  return { source: "public-html", totalContributions, activeDays, weeks };
}

async function fetchGraphqlCalendar(username, token) {
  const res = await fetch("https://api.github.com/graphql", {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
      "User-Agent": USER_AGENT,
    },
    body: JSON.stringify({
      query: GRAPHQL_CALENDAR_QUERY,
      variables: { login: username },
    }),
  });
  if (!res.ok) {
    throw new Error(`GraphQL HTTP ${res.status}: ${res.statusText}`);
  }
  const parsed = await res.json();
  if (parsed.errors?.length) {
    throw new Error(`GraphQL error: ${parsed.errors[0].message}`);
  }
  const cal = parsed.data.user.contributionsCollection.contributionCalendar;
  const activeDays = cal.weeks
    .flatMap((w) => w.contributionDays)
    .filter((d) => d.contributionCount > 0 || d.contributionLevel !== "NONE").length;

  return {
    source: "graphql",
    totalContributions: cal.totalContributions,
    activeDays,
    weeks: cal.weeks,
  };
}

async function resolveCalendar(username, { ghPat, githubToken }) {
  let htmlCal = null;
  try {
    htmlCal = await fetchHtmlCalendar(username);
  } catch (err) {
    console.warn(`Public HTML calendar fetch failed: ${err.message}`);
  }

  let gqlCal = null;
  const token = ghPat || githubToken;
  if (token && (ghPat || !htmlCal)) {
    try {
      gqlCal = await fetchGraphqlCalendar(username, token);
    } catch (err) {
      console.warn(`GraphQL calendar fetch failed: ${err.message}`);
    }
  }

  if (htmlCal && gqlCal) {
    return gqlCal.totalContributions >= htmlCal.totalContributions &&
      gqlCal.activeDays >= htmlCal.activeDays
      ? gqlCal
      : htmlCal;
  }
  if (htmlCal) return htmlCal;
  if (gqlCal) return gqlCal;
  throw new Error(`Unable to fetch contributions for ${username} from any source`);
}

async function main() {
  const { values } = parseArgs({
    options: {
      username: { type: "string", default: process.env.GITHUB_USERNAME || "sridhantDalai" },
      "out-dir": { type: "string", default: "dist" },
    },
  });

  const username = values.username;
  const outDir = values["out-dir"];
  const ghPat = process.env.GH_PAT || "";
  const githubToken = process.env.GITHUB_TOKEN || "";

  const calendar = await resolveCalendar(username, { ghPat, githubToken });
  console.log(
    `Using ${calendar.source} calendar for ${username}: total=${calendar.totalContributions}, activeDays=${calendar.activeDays}, weeks=${calendar.weeks.length}`
  );

  const gqlPayload = JSON.stringify({
    data: {
      user: {
        contributionsCollection: {
          contributionCalendar: {
            weeks: calendar.weeks,
          },
        },
      },
    },
  });

  const outputs = SNAKE_SPECS.map((spec) => ({
    format: "svg",
    drawOptions: spec.drawOptions,
    animationOptions: { frameByStep: 1, stepDurationMs: 100 },
  }));

  // Feed the resolved full calendar into generateSnakeAnimation's GraphQL fetch
  // so private profile contributions are preserved even without GH_PAT.
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    if (String(url).includes("api.github.com/graphql")) {
      return new Response(gqlPayload, {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return originalFetch(url, init);
  };

  let results;
  try {
    results = await generateSnakeAnimation(
      { platform: "github", username, githubToken: "resolved-calendar" },
      outputs
    );
  } finally {
    globalThis.fetch = originalFetch;
  }

  fs.mkdirSync(outDir, { recursive: true });
  SNAKE_SPECS.forEach((spec, idx) => {
    const svg = results[idx];
    if (!svg) {
      throw new Error(`Empty snake output for ${spec.filename}`);
    }
    const targetPath = path.join(outDir, spec.filename);
    fs.writeFileSync(targetPath, svg, "utf8");
    console.log(`Wrote ${targetPath} (${svg.length} bytes)`);
  });
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
