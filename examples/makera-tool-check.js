// Optional Lovelace card for Makera Companion 0.4.1. Only the operator input is writable.
// Machine actions stay on separate Home Assistant controls, outside this element.
const EN = {
  pending: "Inspect the spindle", verified: "Inspection recorded", idle: "No inspection pending",
  closed: "Check expired", cancel: "Cancel", test: "Cancellation test", wait: "Waiting for Home Assistant…",
  probe: "Wired Z probe", inspectProbe: "Check the fitted probe, its connection and the cable path in person.",
  inspectBit: "Check the actual bit against the setup sheet, including its tip, diameter and seating.",
  confirm: tool => "I verified " + tool + " is installed", done: tool => tool + " checked",
  ready: "No motion requested. Review the job before using the separate control above.",
  cancelOnly: "This dry run can only be cancelled.", wrong: "Check the machine and request a fresh inspection.",
  error: "Could not confirm the response. Check the status before trying again.",
  unknown: "Check the setup sheet", start: "Job start", change: "Tool change", sd: "SD start"
};
const RU = {
  pending: "Проверьте шпиндель", verified: "Проверка записана", idle: "Нет ожидающих проверок",
  closed: "Время вышло", cancel: "Отмена", test: "Тест отмены", wait: "Ожидание Home Assistant…",
  probe: "Проводной щуп Z", inspectProbe: "Лично проверьте щуп, подключение и свободный ход кабеля.",
  inspectBit: "Сверьте тип, диаметр, геометрию и крепление фрезы с картой наладки.",
  confirm: tool => "Подтверждаю установку " + tool, done: tool => tool + " проверен",
  ready: "Движение не запрошено. Сверьте задание перед нажатием отдельной кнопки выше.",
  cancelOnly: "В этом тесте доступна только отмена.", wrong: "Проверьте станок и запросите новую проверку.",
  error: "Ответ не подтверждён. Проверьте состояние перед повторной попыткой.",
  unknown: "Сверьте с картой наладки", start: "Запуск задания", change: "Смена инструмента", sd: "Запуск с SD"
};
const actions = new Map([["Start job", "start"], ["Start SD file", "sd"], ["Confirm tool change", "change"]]);
const styles = `
  :host{display:block;color:var(--primary-text-color,var(--foreground,CanvasText));font:inherit}
  *{box-sizing:border-box}
  ha-card{display:block;padding:16px;overflow-wrap:anywhere}
  header,.tool{display:flex;gap:10px;align-items:center}
  header{font-size:14px;font-weight:600;justify-content:space-between}
  time{font-variant-numeric:tabular-nums;color:var(--secondary-text-color,var(--muted-foreground,GrayText))}
  .tool{margin:16px 0 4px;font-size:19px;line-height:1.3;font-weight:620}
  .id{border:1px solid var(--divider-color,var(--border,GrayText));padding:4px 9px;border-radius:8px;
      font:600 18px/1.3 var(--font-mono,monospace);font-variant-numeric:tabular-nums}
  .file,.hint,.status{line-height:1.45;font-size:14px}
  .file{margin-top:9px;font-variant-numeric:tabular-nums;color:var(--secondary-text-color,var(--muted-foreground,GrayText))}
  .hint{margin:12px 0}
  .actions{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:10px}
  button{min-height:48px;padding:10px 14px;font:inherit;font-size:14px;font-weight:600;line-height:1.33;
      border-radius:var(--radius,12px);color:inherit;background:transparent;cursor:pointer;
      border:1px solid var(--divider-color,var(--border,GrayText));touch-action:manipulation}
  button:focus-visible{outline:3px solid var(--primary-color,var(--ring,Highlight));outline-offset:3px}
  button:disabled{opacity:.58;cursor:default}
  button:not(:disabled):hover{filter:brightness(1.08)}
  .verify{background:var(--primary-color,var(--primary,Highlight));color:var(--text-primary-color,var(--primary-foreground,HighlightText));border-color:transparent}
  .checked{color:var(--success-color,var(--success,SeaGreen));font-weight:600}
  .status:not(:empty){margin-top:9px}
`;

class MakeraToolCheck extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({mode: "open"});
  }

  setConfig(config) {
    const id = /^sensor\.([a-z0-9_]+)_tool_check$/.exec(config.entity || "");
    if (!id) throw new Error("Set entity to the machine's tool_check sensor");
    this._prefix = id[1];
    this._language = config.language;
    this._refresh();
  }

  set hass(value) { this._hass = value; this._refresh(); }
  getCardSize() { return 4; }
  connectedCallback() { this._refresh(); }
  disconnectedCallback() { clearInterval(this._timer); this._key = this._tick = null; }

  _snapshot() {
    const h = this._hass, p = this._prefix;
    if (!h || !p) return null;
    const sensor = "sensor." + p + "_tool_check", input = "text." + p + "_physical_tool";
    const check = h.states[sensor], a = check?.attributes || {}, phase = check?.state;
    const machine = h.states["sensor." + p + "_state"]?.state;
    const action = actions.get(a.action);
    const test = a.test_only === true, verified = phase === "verified";
    const active = phase === "awaiting" || verified;
    const expires = Date.parse(a.expires_at);
    const connected = h.connected !== false && h.connection?.connected !== false;
    const registered = h.entities?.[sensor], target = h.entities?.[input];
    // Reject mismatched devices, even when their entity IDs happen to have the same prefix.
    const paired = !h.entities || (registered?.device_id && registered.device_id === target?.device_id &&
      (!registered.platform || registered.platform === "makera_companion") &&
      (!target.platform || target.platform === "makera_companion"));
    const canReply = active && paired && connected && h.user?.id && h.states[input]?.state === "" &&
      h.states["binary_sensor." + p + "_online"]?.state === "on" && Number.isFinite(expires);
    const valid = canReply && a.test_only == null && phase === "awaiting" && action &&
      machine === (action === "change" ? "Tool" : "Idle") &&
      /^T(?:0|[1-9]\d{0,3})$/.test(a.tool) && !["T8888","T9999"].includes(a.tool) &&
      typeof a.tool === "string" && typeof a.code === "string" && /^\d{6}$/.test(a.code);
    const ru = (this._language || h.language || "en").startsWith("ru");
    // Bind the handler to the exact screen the person inspected. Never look up a replacement code on tap.
    const key = JSON.stringify([sensor, registered?.device_id, h.user?.id, phase, check?.last_changed,
      a.action, a.tool, a.code, a.file, a.label, a.options, a.expires_at, test, valid, canReply, ru]);
    return {key, a, phase, active, canReply, valid, input, verified, action, test, expires, ru};
  }

  _refresh() {
    const r = this._snapshot();
    if (!this.isConnected || !r || r.key === this._key) return;
    this._key = r.key;
    this._tick = null;
    clearInterval(this._timer);
    const t = r.ru ? RU : EN, a = r.a;
    const response = r.valid ? a.tool + " " + a.code : null;
    const root = this.shadowRoot;
    root.replaceChildren();
    const add = (tag, parent, text, cls) => {
      const node = document.createElement(tag);
      node.textContent = text || "";
      if (cls) node.className = cls;
      parent.appendChild(node);
      return node;
    };
    add("style", root, styles);
    const card = add("ha-card", root);
    const header = add("header", card);
    const title = add("span", header, r.phase === "idle" ? t.idle : t.wrong);
    title.setAttribute("role", "status");
    if (!r.active) {
      this._sent = this._failed = null;
      return;
    }
    const clock = add("time", header);
    title.textContent = r.test ? t.test : r.verified ? t.verified : t.pending;
    const tool = add("div", card, "", "tool");
    add("span", tool, a.tool || "?", "id");
    const label = String(a.label || "").replace(/^T\d+ · /, "");
    add("span", tool, a.tool === "T0" ? t.probe : (!label || label === "check the setup sheet" ? t.unknown : label));
    let options = a.options || "";
    if (r.ru) options = options.replace("no leveling","без выравнивания").replace("leveling","сетка")
      .replace("mm clearance","мм зазор").replace("same-tool override","пропуск смены")
      .replace("motion override","симуляция отключена").replace("overlap allowed","перекрытие разрешено")
      .replace("file contents unknown, check the SD file","сверьте файл на SD");
    add("div", card, [t[r.action], a.file, options].filter(Boolean).join(" · "), "file");
    const hint = r.test ? t.cancelOnly : r.verified ? t.ready : !r.valid ? t.wrong :
      a.tool === "T0" ? t.inspectProbe : t.inspectBit;
    add("div", card, hint, "hint");
    const row = add("div", card, "", "actions");
    const verify = r.valid ? add("button", row, t.confirm(a.tool), "verify") : null;
    if (!verify) add("span", row, r.verified ? "✓ " + t.done(a.tool) : "", "checked");
    const cancel = add("button", row, t.cancel, "cancel");
    const status = add("div", card, "", "status");
    status.setAttribute("role", "status");
    const tick = () => {
      const seconds = Math.ceil((r.expires - Date.now()) / 1000);
      const expired = !(seconds > 0);
      clock.textContent = expired ? t.closed : [Math.floor(seconds / 60), seconds % 60]
        .map(n => String(n).padStart(2, "0")).join(":");
      cancel.disabled = expired || !r.canReply || this._busy || this._sent === r.key;
      if (verify) verify.disabled = cancel.disabled || this._failed === r.key;
      if (expired) clearInterval(this._timer);
    };
    this._timer = setInterval(tick, 500);
    this._tick = tick;
    tick();
    const send = async (event, approve) => {
      if (!event.isTrusted || event.detail > 1 || event.currentTarget.disabled || !this.isConnected ||
          !root.contains(event.currentTarget) || this._busy || this._sent === r.key ||
          !r.canReply || (approve && !r.valid) || Date.now() >= r.expires ||
          this._snapshot()?.key !== r.key) return;
      this._busy = true;
      tick();
      status.textContent = t.wait;
      try {
        await this._hass.callService("text", "set_value", {
          entity_id: r.input, value: approve ? response : "cancel"
        });
        // Only HA can report success and expose a verified action. Never update optimistically.
        if (this._key === r.key) this._sent = r.key;
      } catch {
        if (this._key === r.key) this._failed = r.key;
        status.textContent = t.error;
      } finally {
        this._busy = false;
        this._tick?.();
      }
    };
    if (verify) verify.addEventListener("click", e => send(e, true));
    cancel.addEventListener("click", e => send(e, false));
  }
}

if (!customElements.get("makera-tool-check")) customElements.define("makera-tool-check", MakeraToolCheck);
