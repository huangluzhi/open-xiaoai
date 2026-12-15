"use strict";
const get = id => document.getElementById(id);
const modes = {
  live: ["实时对话", "声音发送给 Gemini Live，回答在音箱播放。可连续追问，不保留会话文字。", "M3 12h3l3-9 5 18 3-9h4"],
  text: ["文字听写", "在电脑本地转成文字。可选自动复制或键入当前窗口，不保留录音。", "M4 6h16M4 12h16M4 18h10"],
  audio: ["音频输入", "将音箱作为麦克风。请在输出设置选择虚拟声卡、开启 WAV 下载，或连接本机音频接口。", "M9 5a3 3 0 0 1 6 0v6a3 3 0 0 1-6 0ZM5 10v1a7 7 0 0 0 14 0v-1M12 18v4"],
  both: ["音频＋文字", "一边输出麦克风声音，一边在本机听写。WAV 下载需要在输出设置中开启。", "M3 7v10M7 4v16M11 9v6M15 8h6M15 12h6M15 16h4"],
  agent: ["外部助手", "本机转写后将文字发送到你配置的对话接口或 Webhook，可用 Windows 语音播报。", "M4 4h16v13H9l-5 4ZM8 9h8M8 13h5"],
  gate: ["口令分流", "上升双音后单独说一个已设置的唤醒词，听到短音后再说内容。等待口令时只做本机识别。", "M4 12h4c5 0 4-6 9-6h3m-3-3 3 3-3 3M8 12c5 0 4 6 9 6h3m-3-3 3 3-3 3"]
};
const fields = ["timeout", "idle_timeout", "model", "instruction", "voice", "device", "engine"];
const toggles = ["standby", "voice_wake", "record", "speak"];
const wave = get("wave");
const points = Array(73).fill(0);
let saved, selected, clearKey, latest, previewBlob, toastTimer, lastDebugCount = -1, sampleAudioUrl;

async function api(path, body, binary = false) {
  const raw = body instanceof ArrayBuffer;
  const response = await fetch("/api/" + path, {
    method: body === undefined ? "GET" : "POST",
    headers: {"X-LX06": "1", "Content-Type": raw ? "application/octet-stream" : "application/json"},
    body: raw ? body : JSON.stringify(body)
  });
  if (!response.ok) throw new Error((await response.json()).error);
  return binary ? response.blob() : response.json();
}

function notice(message) {
  get("toast").textContent = message;
  get("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => get("toast").hidden = true, 4200);
}

function action(id, handler) {
  get(id).onclick = async () => {
    try { await handler(); }
    catch (error) { notice(error.message); }
  };
}

function navigate() {
  const name = location.hash.slice(1);
  const section = ["desk", "wake", "routes", "models", "tasks"].includes(name) ? name : "desk";
  document.querySelectorAll("section").forEach(item => item.hidden = item.id !== section);
  document.querySelectorAll("nav a").forEach(item => item.classList.toggle("active", item.hash === "#" + section));
  window.scrollTo(0, 0);
  if (section === "tasks") loadTasks();
}
window.onhashchange = navigate;
document.querySelectorAll("[data-go]").forEach(button => button.onclick = () => location.hash = button.dataset.go);
navigate();

function dirty() {
  get("savebar").hidden = false;
}
function select(mode) {
  selected = mode;
  get("modeHelp").textContent = modes[mode][1];
  for (const item of get("modes").children) {
    item.setAttribute("aria-pressed", String(item.dataset.mode === mode));
  }
}
for (const [mode, [name, description, path]] of Object.entries(modes)) {
  const button = document.createElement("button");
  button.dataset.mode = mode;
  button.title = description;
  button.innerHTML = '<svg class="icon" viewBox="0 0 24 24"><path d="' + path + '"/></svg>';
  button.append(name);
  button.onclick = () => { select(mode); dirty(); };
  get("modes").append(button);
}

function addRule(word = "", mode = "text", aliases = []) {
  const row = document.createElement("div");
  row.className = "rule";
  const input = document.createElement("input");
  input.type = "text";
  input.placeholder = "输入唤醒词";
  input.setAttribute("aria-label", "唤醒词");
  input.maxLength = 32;
  input.value = word;
  const target = document.createElement("select");
  target.setAttribute("aria-label", "唤醒模式");
  for (const [key, [label]] of Object.entries(modes)) {
    if (key !== "gate") target.add(new Option(label, key));
  }
  target.value = mode;
  const remove = document.createElement("button");
  remove.textContent = "删除";
  remove.onclick = () => { row.remove(); dirty(); };
  const detail = document.createElement("details");
  detail.className = "aliases";
  const label = document.createElement("summary");
  const alternatives = document.createElement("input");
  alternatives.type = "text";
  alternatives.setAttribute("aria-label", "识别别名");
  alternatives.placeholder = "填入经常识别错的整句，多个用逗号分隔";
  alternatives.value = aliases.join("，");
  const showAliases = () => {
    label.textContent = alternatives.value.trim() ? "识别别名 · " + alternatives.value.trim() : "添加识别别名";
  };
  alternatives.oninput = showAliases;
  input.onchange = () => {
    if (word && input.value.trim() !== word) {
      alternatives.value = "";
      showAliases();
    }
  };
  showAliases();
  detail.append(label, alternatives);
  row.append(input, target, remove, detail);
  get("rules").append(row);
  return input;
}
action("add", () => { addRule().focus(); dirty(); });

function integrationType() {
  get("chat").hidden = get("kind").value !== "chat";
  get("hook").hidden = !get("chat").hidden;
}
get("kind").onchange = integrationType;
function load(settings) {
  saved = settings;
  clearKey = false;
  select(settings.mode);
  for (const field of fields) get(field).value = settings[field];
  for (const field of toggles) get(field).checked = settings[field];
  document.querySelector('input[value="' + settings.destination + '"]').checked = true;
  get("rules").replaceChildren();
  for (const rule of settings.rules) addRule(rule.word, rule.mode, rule.aliases);
  const integration = settings.integration;
  for (const field of ["kind", "url", "prompt"]) get(field).value = integration[field];
  get("chatModel").value = integration.model;
  get("secret").value = "";
  get("secret").placeholder = integration.has_key ? "已加密保存，留空沿用" : "可选";
  get("removeKey").hidden = !integration.has_key;
  integrationType();
  get("savebar").hidden = true;
}
document.querySelector("main").oninput = event => {
  if (!["sample", "file", "profileDebug", "taskInput"].includes(event.target.id) && !event.target.closest("#debugSamples")) dirty();
};
action("cancel", () => load(saved));
action("removeKey", () => {
  clearKey = true;
  get("secret").value = "";
  get("secret").placeholder = "保存后移除密钥";
  dirty();
});
action("save", async () => {
  if (!get("timeout").value || !get("timeout").checkValidity()) throw new Error("会话时长请填 10 至 90 的整数");
  const settings = {mode: selected, destination: document.querySelector("input[name=destination]:checked").value};
  for (const field of fields) settings[field] = get(field).value.trim();
  for (const field of toggles) settings[field] = get(field).checked;
  settings.rules = [...get("rules").children].map(row => ({
    word: row.children[0].value.trim(), mode: row.children[1].value,
    aliases: row.querySelector(".aliases input").value.split(/[,，、]/).map(value => value.trim()).filter(Boolean)
  }));
  if (settings.rules.some(rule => rule.word.length < 2)) throw new Error("每个唤醒词请填写至少两个字");
  settings.integration = {kind: get("kind").value, url: get("url").value.trim(),
                          model: get("chatModel").value, prompt: get("prompt").value};
  const request = {settings};
  if (clearKey || get("secret").value) request.secret = get("secret").value;
  load(await api("config", request));
  notice(latest?.active ? "已保存，启动模式与输出设置在下次会话使用" : "设置已保存");
});
action("clear", () => api("clear", {}));
action("stop", () => api("stop", {}));
action("triggerNote", async () => {
  const result = await api("trigger", {mode: "text", destination: "type", toggle: true});
  notice(result.action === "stopped" ? "已停止小爱记" : "已触发小爱记，听到提示音后请说话");
});
action("copy", async () => {
  await navigator.clipboard.writeText(latest.lines.map(line => line.text).join("\n"));
  notice("已复制会话文字");
});
action("download", async () => {
  const link = document.createElement("a");
  link.download = "LX06-" + Date.now() + ".wav";
  link.href = URL.createObjectURL(await api("wav", undefined, true));
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 5000);
});

function draw(level) {
  points.shift();
  points.push(level);
  const scale = window.devicePixelRatio;
  wave.width = wave.clientWidth * scale;
  wave.height = wave.clientHeight * scale;
  const context = wave.getContext("2d");
  context.scale(scale, scale);
  const middle = wave.clientHeight / 2;
  const width = wave.clientWidth / points.length;
  context.lineWidth = Math.min(3, width * .56);
  context.lineCap = "round";
  points.forEach((value, index) => {
    const height = Math.max(0.6, value / 100 * (middle - 4));
    const x = (index + .5) * width;
    context.strokeStyle = value ? "#ff8849" : "#98978b";
    context.beginPath();
    context.moveTo(x, middle - height);
    context.lineTo(x, middle + height);
    context.stroke();
  });
}

function update(state) {
  const mode = state.active;
  const local = state.device_wake;
  const onSpeaker = local?.online && local.assigned === "local" && local.state === "local";
  get("duration").textContent = new Date(state.seconds * 1000).toISOString().slice(14, 19);
  get("activity").textContent = mode === "enroll" ? "个人校准中" : mode ? modes[mode][0] + "中" : onSpeaker ? "音箱监听唤醒词" :
    state.waking ? "电脑监听唤醒词" : "等待会话";
  if (mode === "text" && state.fallback) get("activity").textContent = "本地听写中 · 仅工作台";
  get("contact").textContent = state.last_contact ? "最近连接 " + state.last_contact : "本次启动后尚未连接";
  const status = local?.online ? (onSpeaker ? "音箱识别中" :
    local.assigned === "local" ? "音箱准备模型中" : local.assigned === "pc" ? "使用电脑识别" : "音箱待机识别已暂停") :
    state.poll ? "当前固件仅支持电脑识别" : "等待音箱上报状态";
  get("firmware").textContent = status + (local?.online && local.problem ? " · " + local.problem : "");
  const lowMemory = local?.online && local.ram < 176 * 1024;
  get("resource").textContent = local?.online ?
    "音箱内存 " + Math.round(local.ram / 1024) + " MiB，当前可用 " + Math.floor(local.avail / 1024) +
    " MiB。数据区可用 " + Math.floor(local.data / 1024) + " MiB。" +
    (lowMemory ? "当前模型要求至少 176 MiB 总内存。请使用电脑识别，选择仅音箱会暂停直唤。" : "") : "";
  get("wakeHelp").textContent = state.active ? "当前会话中。先结束会话，等恢复待机后再说下一个唤醒词。" :
    state.waking || onSpeaker ? "直接说已保存的唤醒词，不用先喊「小爱同学」。" :
    "可在工作台选择「口令分流」，说「小爱同学，开始双子对话」，听到双音后说唤醒词，等短音再说内容。";
  get("gemini").textContent = state.gemini ? "已读取密钥" : "未配置";
  get("gemini").classList.toggle("good", state.gemini);
  get("problem").textContent = state.asr ? state.problem : "本地识别不可用。请检查依赖、运行 install_asr.py 后重启。实时对话和纯音频仍可使用。";
  get("problem").hidden = state.asr && !state.problem;
  if (state.profile) showProfile(state);
  if (!state.bridge) {
    get("activity").textContent = "等待音箱端口";
    get("contact").textContent = "可配置和试音";
    get("problem").hidden = false;
    get("problem").textContent = state.bind_error || "正在连接音箱服务，设置保存在本机。";
  }
  get("level").textContent = state.level + "%";
  draw(state.level);
  get("stop").disabled = !mode;
  get("triggerNote").textContent = mode ? "停止当前会话" : state.triggering ? "正在唤醒…" : "立即开始小爱记";
  get("copy").disabled = !state.lines.length;
  get("clear").disabled = !state.lines.length && !state.recorded && !state.partial;
  get("download").disabled = !state.recorded;
  const box = get("lines");
  const rows = state.lines.concat(state.partial ? [{role:"draft", text:state.partial}] : []);
  if (box.dataset.version !== JSON.stringify(rows)) {
    box.dataset.version = JSON.stringify(rows);
    box.replaceChildren();
    box.classList.toggle("empty", !rows.length);
    for (const row of rows) {
      const line = document.createElement("p");
      line.className = row.role;
      line.textContent = (row.role === "assistant" ? "助手　" : "") + row.text;
      box.append(line);
    }
    box.scrollTop = box.scrollHeight;
  }
  if (!rows.length) {
    const hint = mode === "gate" ? "请说唤醒词" : mode === "live" ? "实时对话不保存文字" :
      mode === "audio" ? "仅输出音频" : mode ? "正在听写…" : "选择听写模式并启动会话\n识别出的文字会显示在这里";
    if (box.textContent !== hint) box.textContent = hint;
  }
  latest = state;
}

function showProfile(state) {
  const info = state.profile;
  const training = state.active === "enroll";
  get("profileState").textContent = training ? "跟读中" : info.preparing ? "准备中" :
    info.armed ? "等待开始" : info.enabled ? "已启用" : info.saved ? "已停用" : "未校准";
  get("profileState").classList.toggle("good", info.enabled);
  const box = get("profileProgress");
  box.hidden = !info.note && !info.report && !info.preparing;
  box.textContent = training ? "第 " + info.step + " / " + info.total + " 个，听到短音后读「" + info.prompt + "」" :
    info.preparing ? "正在生成本地跟读提示，请稍候" : info.note;
  if (!training && !info.armed && info.report?.added?.length) {
    box.textContent += "　通过验证的词：" + info.report.added.join("、");
  }
  get("profileArm").textContent = training ? "结束校准" : info.armed ? "取消等待" : "准备跟读校准";
  get("profileArm").disabled = info.preparing || Boolean(state.active && !training);
  get("profileToggle").hidden = get("profileDelete").hidden = !info.saved || training || info.armed;
  get("profileToggle").textContent = info.enabled ? "停用模板" : "启用模板";
  const count = info.debug_count || 0;
  get("debugSamples").hidden = !count;
  if (count !== lastDebugCount) {
    lastDebugCount = count;
    if (count > 0) loadSamples();
    else get("sampleList").replaceChildren();
  }
}

async function playSample(index, cut) {
  const blob = await api("profile/sample/" + index + "/" + (cut ? "cut.wav" : "raw.wav"), undefined, true);
  const player = get("samplePlayer");
  if (sampleAudioUrl) URL.revokeObjectURL(sampleAudioUrl);
  sampleAudioUrl = URL.createObjectURL(blob);
  player.src = sampleAudioUrl;
  await player.play();
}

function drawSampleWave(canvas, item) {
  const bars = item.waveform || [];
  const scale = window.devicePixelRatio || 1;
  const w = canvas.clientWidth || 300;
  const h = 54;
  canvas.width = w * scale;
  canvas.height = h * scale;
  const ctx = canvas.getContext("2d");
  ctx.scale(scale, scale);
  ctx.clearRect(0, 0, w, h);
  const total = Math.max(1, item.total_frames || bars.length || 1);
  if (item.end_frame > item.start_frame) {
    const x1 = (item.start_frame / total) * w;
    const x2 = (item.end_frame / total) * w;
    ctx.fillStyle = "rgba(237, 97, 43, 0.16)";
    ctx.fillRect(x1, 0, Math.max(2, x2 - x1), h);
  }
  const bw = w / Math.max(1, bars.length);
  bars.forEach((v, idx) => {
    const bh = Math.max(2, (v / 100) * (h - 6));
    const framePos = (idx / Math.max(1, bars.length)) * total;
    const inside = framePos >= item.start_frame && framePos <= item.end_frame;
    ctx.fillStyle = inside ? "#ed612b" : "#b8b4a8";
    ctx.fillRect(idx * bw + 0.5, (h - bh) / 2, Math.max(1.2, bw - 1), bh);
  });
}

function renderSampleCard(item) {
  const card = document.createElement("div");
  card.className = "sample-card";
  const head = document.createElement("div");
  head.className = "row";
  const title = document.createElement("strong");
  title.textContent = "#" + String(item.index).padStart(2, "0") + " " + item.round + " · " + item.prompt;
  const badge = document.createElement("span");
  badge.className = "badge" + (item.valid ? " good" : "");
  badge.textContent = item.valid ? "有效" : ("无效 · " + (item.reason || "未通过"));
  head.append(title, badge);

  const meta = document.createElement("div");
  meta.className = "sample-meta";
  meta.textContent = "识别: " + (item.asr_text || "（空）") + " ｜ 时长 " + item.voiced_ms + "ms ｜ SNR " + item.snr_db + "dB ｜ 峰值/底噪 " + item.peak_rms + "/" + item.floor_rms;

  const canvas = document.createElement("canvas");
  canvas.className = "sample-wave";

  const controls = document.createElement("div");
  controls.className = "sample-controls";
  const playRaw = document.createElement("button");
  playRaw.textContent = "听原声";
  playRaw.onclick = () => playSample(item.index, false).catch(e => notice(e.message));
  const playCut = document.createElement("button");
  playCut.textContent = "听切分";
  playCut.onclick = () => playSample(item.index, true).catch(e => notice(e.message));

  const startIn = document.createElement("input");
  startIn.type = "number";
  startIn.min = 0;
  startIn.max = Math.max(1, item.total_frames);
  startIn.value = item.start_frame;
  startIn.title = "起始帧 (每帧20ms)";
  const endIn = document.createElement("input");
  endIn.type = "number";
  endIn.min = 1;
  endIn.max = Math.max(1, item.total_frames);
  endIn.value = item.end_frame;
  endIn.title = "结束帧 (每帧20ms)";

  const applyBtn = document.createElement("button");
  applyBtn.textContent = "应用切分";
  applyBtn.onclick = async () => {
    try {
      const updated = await api("profile/sample/" + item.index + "/trim", {
        start_frame: Number(startIn.value),
        end_frame: Number(endIn.value)
      });
      card.replaceWith(renderSampleCard(updated));
      notice("已更新样本 #" + item.index);
    } catch (e) { notice(e.message); }
  };

  const resetBtn = document.createElement("button");
  resetBtn.textContent = "重置自动";
  resetBtn.onclick = async () => {
    try {
      const updated = await api("profile/sample/" + item.index + "/trim", {reset: true});
      card.replaceWith(renderSampleCard(updated));
      notice("已重置样本 #" + item.index);
    } catch (e) { notice(e.message); }
  };

  controls.append(playRaw, playCut, startIn, endIn, applyBtn, resetBtn);
  card.append(head, meta, canvas, controls);
  requestAnimationFrame(() => drawSampleWave(canvas, item));
  return card;
}

async function loadSamples() {
  try {
    const data = await api("profile/samples");
    const list = get("sampleList");
    list.replaceChildren();
    const validCount = (data.samples || []).filter(s => s.valid).length;
    get("debugSummary").textContent = "已暂存 " + (data.count || 0) + " 条校准录音（有效 " + validCount + " 条）。可试听原声、调整切分帧范围后重新生成模板。";
    for (const item of (data.samples || [])) {
      list.append(renderSampleCard(item));
    }
  } catch (e) { notice(e.message); }
}

action("reevaluateSamples", async () => {
  const statusData = await api("profile/reevaluate", {});
  latest.profile = statusData;
  showProfile(latest);
  await loadSamples();
  notice(statusData.note || "已重新评估样本");
});
action("clearDebugSamples", async () => {
  if (!confirm("确定清空本机暂存的调试录音吗？")) return;
  const statusData = await api("profile/clear-debug", {});
  latest.profile = statusData;
  showProfile(latest);
  notice("已清空调试录音");
});

async function profileAction(operation, body = {}) {
  get("profileArm").disabled = true;
  try {
    const profile = await api("profile/" + operation, body);
    latest.profile = profile;
    showProfile(latest);
  } finally {
    get("profileArm").disabled = false;
  }
}
action("profileArm", async () => {
  if (latest.active === "enroll") return api("stop", {});
  if (latest.profile.armed) return profileAction("cancel");
  if (!get("savebar").hidden) throw new Error("请先保存设置");
  const debug = get("profileDebug").checked;
  const msg = debug
    ? "校准约 75 秒，需听到提示后跟读。本次将暂存 22 条录音在本机用于排查，排查完可随时清空。确认后请等待后台显示已就绪。"
    : "校准约 75 秒，需听到提示后跟读。仅将通过验证的发音模板加密保存在本机。确认后请等待后台显示已就绪。";
  if (confirm(msg)) {
    await profileAction("arm", {debug});
  }
});
action("profileToggle", () => profileAction(latest.profile.enabled ? "disable" : "enable"));
action("profileDelete", () => {
  if (confirm("确定永久删除本机保存的个人发音模板吗？")) return profileAction("delete");
});
async function refresh() {
  try {
    if (!saved) {
      const config = await api("config");
      get("peer").textContent = config.speaker;
      get("device").add(new Option("不连接虚拟声卡", ""));
      for (const name of config.devices) get("device").add(new Option(name, name));
      if (config.settings.device && !config.devices.includes(config.settings.device)) {
        get("device").add(new Option("上次设备不可用，请重选", config.settings.device));
      }
      load(config.settings);
    }
    update(await api("state"));
    get("health").classList.add("good");
    get("health").textContent = "本机服务运行中";
    if (location.hash === "#tasks") await loadTasks();
  } catch (error) {
    get("health").classList.remove("good");
    get("health").textContent = "本机服务断开";
  } finally {
    setTimeout(refresh, latest?.active ? 160 : 1200);
  }
}
refresh();

async function verify(blob, output) {
  output.hidden = false;
  output.textContent = "正在本地识别…";
  try {
    if (blob.size > 16000000) throw new Error("请选择 16 MB 以内的短音频");
    const context = new OfflineAudioContext(1, 16000, 16000);
    const decoded = await context.decodeAudioData(await blob.arrayBuffer());
    const samples = decoded.getChannelData(0).subarray(0, 160000);
    const pcm = Int16Array.from(samples, sample => Math.min(32767, Math.max(-32768, sample * 32768)));
    const result = await api("test", pcm.buffer);
    const label = result.mode ? "命中「" + result.word + "」 → " + modes[result.mode][0] : "未匹配已保存的唤醒词";
    output.textContent = (decoded.duration > 10 ? "前 10 秒 · " : "") + (result.text || "未听清") + "　/　" + label;
    if (location.hash === "#tasks") await loadTasks();
  } catch (error) {
    output.textContent = "试音失败，请检查音频格式和本机服务";
  }
}
let recorder;
action("mic", async () => {
  if (recorder?.state === "recording") { recorder.stop(); return; }
  const stream = await navigator.mediaDevices.getUserMedia({audio:true});
  try {
    recorder = new MediaRecorder(stream);
    get("mic").textContent = "结束试读";
    const chunks = [];
    recorder.ondataavailable = event => chunks.push(event.data);
    const timer = setTimeout(() => { if (recorder.state === "recording") recorder.stop(); }, 10000);
    recorder.onstop = () => {
      clearTimeout(timer);
      stream.getTracks().forEach(track => track.stop());
      get("mic").textContent = "开始试读";
      verify(new Blob(chunks, {type:recorder.mimeType}), get("result"));
    };
    recorder.start();
    if (location.hash === "#tasks") await loadTasks();
  } catch (error) {
    stream.getTracks().forEach(track => track.stop());
    throw error;
  }
});
action("upload", () => get("file").click());
get("file").onchange = () => {
  const blob = get("file").files[0];
  if (blob) verify(blob, get("result"));
  get("file").value = "";
};
action("say", async () => {
  get("say").disabled = true;
  try {
    previewBlob = await api("say", {text:get("sample").value}, true);
    const audio = get("preview");
    if (audio.src) URL.revokeObjectURL(audio.src);
    audio.src = URL.createObjectURL(previewBlob);
    audio.hidden = false;
    get("previewResult").textContent = "";
    get("check").disabled = false;
  } finally { get("say").disabled = false; }
});
action("check", () => verify(previewBlob, get("previewResult")));

const TASK_STATUS = {
  clarifying: ["澄清中", ""],
  running: ["执行中", ""],
  done: ["已完成", "good"],
  failed: ["失败", ""],
  cancelled: ["已取消", ""]
};
const TASK_SCALE = {small: "小型", medium: "中型", large: "大型"};

function renderTaskCard(task) {
  const card = document.createElement("div");
  card.className = "task-card";
  const head = document.createElement("div");
  head.className = "row";
  const left = document.createElement("div");
  left.innerHTML = "";
  const title = document.createElement("strong");
  title.textContent = task.title || "电脑助手任务";
  const meta = document.createElement("span");
  meta.className = "task-meta";
  meta.textContent = " #" + task.id + " · " + (TASK_SCALE[task.scale] || task.scale) + (task.tier ? " · " + task.tier : "") + (task.elapsed_ms ? " · " + (task.elapsed_ms / 1000).toFixed(2) + "s" : "");
  left.append(title, meta);

  const [stLabel, stCls] = TASK_STATUS[task.status] || [task.status, ""];
  const badge = document.createElement("span");
  badge.className = "badge" + (stCls ? " " + stCls : "");
  badge.textContent = stLabel;
  head.append(left, badge);
  card.append(head);

  if (task.brief) {
    const brief = document.createElement("div");
    brief.className = "task-block";
    brief.textContent = "交办内容：" + task.brief;
    card.append(brief);
  }
  const resultText = task.result_full || task.result_speech;
  if (resultText) {
    const resBox = document.createElement("div");
    resBox.className = "task-result";
    resBox.textContent = resultText;
    card.append(resBox);
    const btns = document.createElement("div");
    btns.className = "sample-controls";
    const speakBtn = document.createElement("button");
    speakBtn.textContent = "音箱播报";
    speakBtn.onclick = () => api("announce", {text: task.result_speech || resultText}).then(() => notice("已发送音箱播报")).catch(e => notice(e.message));
    const copyBtn = document.createElement("button");
    copyBtn.textContent = "复制结果";
    copyBtn.onclick = () => navigator.clipboard.writeText(resultText).then(() => notice("已复制结果"));
    btns.append(speakBtn, copyBtn);
    card.append(btns);
  }
  const details = document.createElement("details");
  details.className = "aliases";
  const summary = document.createElement("summary");
  summary.textContent = "澄清与流转记录（" + (task.dialogue?.length || 0) + " 轮对话 · " + (task.created_at || "") + "）";
  const log = document.createElement("pre");
  log.className = "task-log";
  const lines = [];
  for (const d of (task.dialogue || [])) {
    lines.push("[" + d.time + "] " + (d.role === "user" ? "你" : "助手") + "：" + d.text);
  }
  for (const ev of (task.events || [])) {
    lines.push(ev);
  }
  log.textContent = lines.join("\n") || "暂无记录";
  details.append(summary, log);
  card.append(details);
  return card;
}

async function loadTasks() {
  try {
    const data = await api("tasks");
    const list = get("taskList");
    const items = data.tasks || [];
    const running = items.filter(t => t.status === "running" || t.status === "clarifying").length;
    get("taskSummary").textContent = items.length ? ("共 " + items.length + " 条交办记录" + (running ? "（" + running + " 条进行中）" : "")) : "暂无交办任务记录。对音箱说「小爱帮」或使用上方输入框即可开始。";
    list.replaceChildren(...items.map(renderTaskCard));
  } catch (e) { notice(e.message); }
}

action("refreshTasks", loadTasks);
action("clearTasks", async () => {
  await api("tasks/clear", {});
  await loadTasks();
  notice("已清空已完成记录");
});
action("taskSend", async () => {
  const input = get("taskInput");
  const text = input.value.trim();
  if (!text) return;
  get("taskSend").disabled = true;
  try {
    const res = await api("tasks/ask", {text});
    get("taskReply").hidden = false;
    get("taskReply").textContent = "助手回复：" + (res.reply || "");
    input.value = "";
    await loadTasks();
  } finally { get("taskSend").disabled = false; }
});
get("taskInput").addEventListener("keydown", event => {
  if (event.key === "Enter") { event.preventDefault(); get("taskSend").click(); }
});
