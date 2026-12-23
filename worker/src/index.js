// Telegramのコマンドを受け取り、GitHub Actionsの起動などを行うCloudflare Workers。
//
// 必要なSecrets(Cloudflareのダッシュボードで「シークレット」として登録する):
//   TELEGRAM_BOT_TOKEN      ボットのトークン
//   TELEGRAM_CHAT_ID        コマンドを受け付けるチャットID(自分のチャットのみ)
//   TELEGRAM_WEBHOOK_SECRET Webhook設定時に指定した秘密のトークン
//   GH_TOKEN                GitHubのトークン(このリポジトリのActionsの実行権限のみ)
//   GH_REPO                 リポジトリ名(例: owner/repo)
//   GH_REF                  ワークフローを実行するブランチ(例: main)

const WORKFLOW_FILE = "earthquake-notification.yml";

const HELP_TEXT = [
  "【使えるコマンド】",
  "/ran：main.pyを実行",
  "/status：各種動作状況",
  "/help：コマンド一覧",
].join("\n");

export default {
  async fetch(request, env) {
    if (request.method !== "POST") {
      return new Response("ok");
    }

    // Telegram以外からの呼び出しを拒否する。
    const secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
    if (!safeEqual(secret, env.TELEGRAM_WEBHOOK_SECRET || "")) {
      return new Response("unauthorized", { status: 401 });
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("ok");
    }

    const message = update.message;
    if (!message || typeof message.text !== "string") {
      return new Response("ok");
    }

    // 自分のチャット以外からのコマンドには反応しない。
    if (String(message.chat?.id) !== String(env.TELEGRAM_CHAT_ID)) {
      console.log("チャットIDが一致しないため無視:", message.chat?.id);
      return new Response("ok");
    }

    const command = parseCommand(message.text);
    if (command) {
      try {
        await handleCommand(command, message, env);
      } catch (error) {
        console.log("コマンド処理エラー:", error.message);
      }
    }

    // Telegramの再送を避けるため、常に200を返す。
    return new Response("ok");
  },
};

function safeEqual(a, b) {
  if (a.length !== b.length || a.length === 0) {
    return false;
  }
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

function parseCommand(text) {
  const first = text.trim().split(/\s+/)[0];
  if (!first.startsWith("/")) {
    return null;
  }
  return first.slice(1).split("@")[0].toLowerCase();
}

async function handleCommand(command, message, env) {
  if (command === "help" || command === "start") {
    await reply(env, message, HELP_TEXT);
  } else if (command === "status") {
    await reply(env, message, await buildStatus(env));
  } else if (command === "ran") {
    await runMain(env, message);
  } else {
    await reply(env, message, "不明なコマンドです。/help で一覧を確認してください。");
  }
}

async function runMain(env, message) {
  await react(env, message, "👀");

  const response = await fetch(
    `https://api.github.com/repos/${env.GH_REPO}/actions/workflows/${WORKFLOW_FILE}/dispatches`,
    {
      method: "POST",
      headers: githubHeaders(env),
      body: JSON.stringify({
        ref: env.GH_REF || "main",
        inputs: { message_id: String(message.message_id) },
      }),
    },
  );

  if (response.status !== 204) {
    console.log("ワークフロー起動エラー: HTTP", response.status);
    await react(env, message, "😢");
  }
}

async function buildStatus(env) {
  const lines = ["【ボットの状況】"];

  try {
    const [recent, scheduled, manual] = await Promise.all([
      fetchRuns(env, "per_page=10"),
      fetchRuns(env, "event=schedule&status=completed&per_page=1"),
      fetchRuns(env, "event=workflow_dispatch&status=completed&per_page=1"),
    ]);

    lines.push(runLine("最終の定期実行", scheduled[0]));
    lines.push(runLine("最終の手動実行", manual[0]));

    const running = recent.some((run) => run.status !== "completed");
    lines.push(`実行状態：${running ? "実行中" : "待機中"}`);
  } catch (error) {
    console.log("実行履歴の取得エラー:", error.message);
    lines.push("実行履歴：取得できませんでした");
  }


  try {
    const response = await fetch(
      `https://raw.githubusercontent.com/${env.GH_REPO}/${env.GH_REF || "main"}/seen_ids.json`,
    );
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}`);
    }
    const data = await response.json();
    const count = Array.isArray(data) ? data.length : Object.keys(data).length;
    lines.push(`通知履歴：${count}件`);
  } catch (error) {
    console.log("通知履歴の取得エラー:", error.message);
    lines.push("通知履歴：取得できませんでした");
  }

  return lines.join("\n");
}

async function fetchRuns(env, query) {
  const response = await fetch(
    `https://api.github.com/repos/${env.GH_REPO}/actions/workflows/${WORKFLOW_FILE}/runs?${query}`,
    { headers: githubHeaders(env) },
  );
  if (!response.ok) {
    throw new Error(`HTTP ${response.status}`);
  }
  return (await response.json()).workflow_runs || [];
}

function runLine(label, run) {
  if (!run) {
    return `${label}：記録なし`;
  }
  return `${label}：${formatJst(run.created_at)}（${conclusionText(run.conclusion)}）`;
}

function conclusionText(conclusion) {
  const names = { success: "成功", failure: "失敗", cancelled: "キャンセル" };
  return names[conclusion] || "不明";
}

function formatJst(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return "不明";
  }
  return date.toLocaleString("ja-JP", {
    timeZone: "Asia/Tokyo",
    year: "numeric",
    month: "long",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function githubHeaders(env) {
  return {
    Accept: "application/vnd.github+json",
    Authorization: `Bearer ${env.GH_TOKEN}`,
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "earthquake-bot-commands",
  };
}

async function telegram(env, method, payload) {
  // URLにトークンが含まれるため、ログにはURLを出さない。
  const response = await fetch(
    `https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
  if (!response.ok) {
    console.log(`Telegram ${method} エラー: HTTP`, response.status);
  }
  return response.ok;
}

function reply(env, message, text) {
  return telegram(env, "sendMessage", {
    chat_id: message.chat.id,
    text,
    reply_parameters: { message_id: message.message_id },
  });
}

function react(env, message, emoji) {
  return telegram(env, "setMessageReaction", {
    chat_id: message.chat.id,
    message_id: message.message_id,
    reaction: [{ type: "emoji", emoji }],
  });
}
