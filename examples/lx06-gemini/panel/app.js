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
const fields = ["timeout", "model", "instruction", "voice", "device", "engine"];
const toggles = ["standby", "record", "speak"];
const wave = get("wave");
const points = Array(73).fill(0);
let saved, selected, clearKey, latest, previewBlob, toastTimer;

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
  const section = ["desk", "wake", "routes", "models"].includes(name) ? name : "desk";
  document.querySelectorAll("section").forEach(item => item.hidden = item.id !== section);
  document.querySelectorAll("nav a").forEach(item => item.classList.toggle("active", item.hash === "#" + section));
  window.scrollTo(0, 0);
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
  if (!["sample", "file"].includes(event.target.id)) dirty();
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
  get("activity").textContent = mode ? modes[mode][0] + "中" : onSpeaker ? "音箱监听唤醒词" :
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
  if (!state.bridge) {
    get("activity").textContent = "等待音箱端口";
    get("contact").textContent = "可配置和试音";
    get("problem").hidden = false;
    get("problem").textContent = state.bind_error || "正在连接音箱服务，设置保存在本机。";
  }
  get("level").textContent = state.level + "%";
  draw(state.level);
  get("stop").disabled = !mode;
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
