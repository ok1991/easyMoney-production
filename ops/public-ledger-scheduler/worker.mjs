import calendar from "../../Strategy4/core/exchange-calendar.json" with { type: "json" };

const dispatchUrl = "https://api.github.com/repos/ok1991/easyMoney-production/actions/workflows/public-ledger.yml/dispatches";
const snapshotUrl = "https://etf.imlam.com/data/public-snapshot.json";
const dispatchCron = "52 10 * * MON-FRI";
const freshnessCron = "55 11 * * MON-FRI";
const beijingClock = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23"
});

async function dispatch(token) {
  if (!token) {
    throw new Error("Missing GITHUB_ACTIONS_TOKEN Worker secret");
  }

  const response = await fetch(dispatchUrl, {
    method: "POST",
    redirect: "manual",
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
      "User-Agent": "easymoney-public-ledger-scheduler",
      "X-GitHub-Api-Version": "2022-11-28"
    },
    body: JSON.stringify({ ref: "main", inputs: { source: "cloudflare" } })
  });

  if (response.status >= 300 && response.status < 400) {
    throw new Error(`GitHub workflow dispatch was redirected (HTTP ${response.status})`);
  }
  if (!response.ok) {
    throw new Error(`GitHub workflow dispatch failed (HTTP ${response.status})`);
  }
}

function dateKey(day) {
  return day.toISOString().slice(0, 10);
}

function isSession(day, provisional) {
  const year = day.getUTCFullYear();
  const entry = calendar[year];
  if (entry?.status === "provisional") {
    provisional.add(year);
  } else if (entry?.status !== "exchange_confirmed") {
    throw new Error(`尚未配置 ${year} 年交易日历`);
  }
  const weekday = day.getUTCDay();
  const key = dateKey(day);
  return weekday !== 0 && weekday !== 6 && !entry.holidays.some(([start, end]) => start <= key && key <= end);
}

function latestClose(today, hour, minute, provisional) {
  const cursor = new Date(`${today}T00:00:00Z`);
  if (Number(hour) * 60 + Number(minute) < 15 * 60 + 5) {
    isSession(cursor, provisional);
    cursor.setUTCDate(cursor.getUTCDate() - 1);
  }
  while (!isSession(cursor, provisional)) {
    cursor.setUTCDate(cursor.getUTCDate() - 1);
  }
  return dateKey(cursor);
}

function validDateKey(value) {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const day = new Date(`${value}T00:00:00Z`);
  return !Number.isNaN(day.getTime()) && dateKey(day) === value;
}

async function checkFreshness(scheduledTime) {
  const local = Object.fromEntries(beijingClock.formatToParts(scheduledTime).map(({ type, value }) => [type, value]));
  const today = `${local.year}-${local.month}-${local.day}`;
  const nextYear = Number(local.year) + 1;
  if (local.month === "12" && Number(local.day) >= 15 && calendar[nextYear]?.status !== "exchange_confirmed") {
    console.warn({
      event: "calendar_review_reminder", date: today, year: nextYear,
      message: `${nextYear} 年交易日历尚未经交易所确认，请核对交易所正式公告。`
    });
  }

  const provisional = new Set();
  let expected;
  function report(status, details = {}) {
    console.log({
      event: "public_snapshot_check", date: today, status, expected,
      calendar: !expected ? "uncertain" : provisional.size ? "provisional" : "exchange_confirmed",
      ...(provisional.size ? { calendar_note: [...provisional].map(year => `${year} 年：${calendar[year].note}`).join("；") } : {}),
      ...details
    });
  }
  try {
    expected = latestClose(today, local.hour, local.minute, provisional);
  } catch (error) {
    report("calendar_uncertain", { reason: error.message });
    return;
  }

  let response;
  try {
    response = await fetch(snapshotUrl, {
      cache: "no-store",
      redirect: "manual",
      signal: AbortSignal.timeout(10_000)
    });
  } catch (error) {
    report("site_unreachable", { reason: `网站请求失败或超时: ${error.message}` });
    return;
  }
  if (response.status >= 300 && response.status < 400) {
    report("site_unreachable", { reason: `快照地址返回重定向 (HTTP ${response.status})` });
    return;
  }
  if (!response.ok) {
    report("site_unreachable", { reason: `HTTP ${response.status}` });
    return;
  }
  const payload = await response.json().catch(() => null);
  const asOf = payload?.account?.as_of;
  if (!validDateKey(asOf)) {
    report("site_unreachable", { reason: "快照缺少有效的收盘日期" });
  } else if (asOf > expected) {
    report("calendar_uncertain", { as_of: asOf, reason: "网站快照晚于日历预计收盘日" });
  } else {
    report(asOf === expected ? "updated" : "stale", { as_of: asOf });
  }
}

export default {
  async scheduled(controller, env) {
    if (controller.cron === dispatchCron) {
      await dispatch(env.GITHUB_ACTIONS_TOKEN);
    } else if (controller.cron === freshnessCron) {
      await checkFreshness(controller.scheduledTime);
    } else {
      throw new Error(`Unexpected schedule: ${controller.cron}`);
    }
  }
};
