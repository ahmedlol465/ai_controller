/* Computer Agent Bridge - content script.
 *
 * Executes page-level actions inside the tab that the agent selected. Synthetic
 * DOM events are used because a WebExtension cannot inject trusted OS input;
 * this works with most sites but not with pages that require trusted events.
 */

"use strict";

(() => {
  let lastX = null;
  let lastY = null;
  let lastClicked = null;

  const INTERACTIVE = [
    "button", "a", "[role=button]", "[role=link]", "[role=menuitem]",
    "[role=checkbox]", "[role=switch]", "[role=tab]", "[role=option]",
    "input", "textarea", "select", "[contenteditable=true]", "[onclick]"
  ].join(",");

  function isVisible(el) {
    if (!el) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = getComputedStyle(el);
    return style.visibility !== "hidden" && style.display !== "none" && style.opacity !== "0";
  }

  function describe(el) {
    if (!el) return null;
    let target = el;
    try {
      target = el.closest(INTERACTIVE) || el;
    } catch (ignored) { /* ignore */ }
    const parts = [];
    const push = (value) => {
      if (value === null || value === undefined) return;
      value = String(value).replace(/\s+/g, " ").trim();
      if (value && value.length < 300 && parts.indexOf(value) === -1) parts.push(value);
    };
    let node = target;
    for (let i = 0; i < 3 && node; i++) {
      if (node.getAttribute) {
        push(node.getAttribute("aria-label"));
        push(node.getAttribute("title"));
        push(node.getAttribute("data-placeholder"));
        push(node.getAttribute("aria-placeholder"));
      }
      node = node.parentElement;
    }
    if (target.isContentEditable) {
      const holder = target.closest("[data-placeholder], [aria-placeholder], [aria-label]");
      if (holder) {
        push(holder.getAttribute("data-placeholder"));
        push(holder.getAttribute("aria-label"));
      }
      const children = target.querySelectorAll("[data-placeholder], [aria-label], [placeholder]");
      for (const child of children) {
        push(child.getAttribute("data-placeholder"));
        push(child.getAttribute("aria-label"));
        push(child.getAttribute("placeholder"));
      }
    }
    let text = (target.innerText || target.value || "").trim();
    if (!text || text.length > 300) text = (el.innerText || el.value || "").trim();
    push(text);
    const placeholder = (target.getAttribute && (
      target.getAttribute("placeholder") ||
      target.getAttribute("aria-placeholder") ||
      target.getAttribute("data-placeholder") ||
      target.getAttribute("aria-label")
    )) || "";
    return {
      label: parts.join(" | ").slice(0, 400),
      tag: target.tagName || null,
      role: (target.getAttribute && target.getAttribute("role")) || (target.isContentEditable ? "textbox" : null),
      placeholder: String(placeholder),
      id: target.id || ""
    };
  }

  function viewport() {
    return {
      width: window.innerWidth,
      height: window.innerHeight,
      dpr: window.devicePixelRatio || 1,
      scrollX: window.scrollX,
      scrollY: window.scrollY
    };
  }

  function mouseEvent(type, x, y, button, buttons, detail) {
    return new MouseEvent(type, {
      bubbles: true,
      cancelable: true,
      composed: true,
      view: window,
      clientX: x,
      clientY: y,
      screenX: x,
      screenY: y,
      button: button,
      buttons: buttons,
      detail: detail || 1
    });
  }

  function pointerEvent(type, x, y, button, buttons) {
    if (typeof PointerEvent !== "function") return null;
    return new PointerEvent(type, {
      bubbles: true,
      cancelable: true,
      composed: true,
      view: window,
      clientX: x,
      clientY: y,
      button: button,
      buttons: buttons,
      pointerId: 1,
      pointerType: "mouse",
      isPrimary: true
    });
  }

  function fire(el, event) {
    try {
      return el.dispatchEvent(event);
    } catch (ignored) {
      return true;
    }
  }

  function clickAt(x, y, buttonName, clicks) {
    const el = document.elementFromPoint(x, y) || document.documentElement;
    lastX = x;
    lastY = y;
    lastClicked = el;
    const button = buttonName === "right" ? 2 : buttonName === "middle" ? 1 : 0;
    const held = button === 0 ? 1 : button === 2 ? 2 : 4;
    for (let i = 0; i < clicks; i++) {
      const downPointer = pointerEvent("pointerdown", x, y, button, held);
      if (downPointer) fire(el, downPointer);
      fire(el, mouseEvent("mousedown", x, y, button, held, 1));
      const upPointer = pointerEvent("pointerup", x, y, button, 0);
      if (upPointer) fire(el, upPointer);
      fire(el, mouseEvent("mouseup", x, y, button, 0, 1));
      if (button === 2) {
        fire(el, mouseEvent("contextmenu", x, y, 2, 0, 1));
      } else {
        let native = null;
        try {
          native = el.closest("a[href], button, input, label, summary, select, textarea");
        } catch (ignored) { /* ignore */ }
        if (native && typeof native.click === "function") {
          try { native.click(); } catch (ignored) {
            fire(el, mouseEvent("click", x, y, button, 0, 1));
          }
        } else {
          fire(el, mouseEvent("click", x, y, button, 0, 1));
        }
        if (clicks === 2) fire(el, mouseEvent("dblclick", x, y, button, 0, 2));
      }
    }
    try {
      if (el.focus) el.focus({ preventScroll: true });
    } catch (ignored) { /* ignore */ }
    return {
      tag: el.tagName || null,
      id: el.id || "",
      text: (el.innerText || "").replace(/\s+/g, " ").slice(0, 120),
      x: x,
      y: y
    };
  }

  function typeText(text) {
    let el = document.activeElement;
    if (!el || el === document.body) el = lastClicked;
    if (!el) throw new Error("no focused element to type into");
    try { el.focus(); } catch (ignored) { /* ignore */ }

    if (el.tagName === "INPUT" || el.tagName === "TEXTAREA") {
      const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const descriptor = Object.getOwnPropertyDescriptor(proto, "value");
      const setter = descriptor && descriptor.set;
      const start = (typeof el.selectionStart === "number") ? el.selectionStart : el.value.length;
      const end = (typeof el.selectionEnd === "number") ? el.selectionEnd : start;
      const next = el.value.slice(0, start) + text + el.value.slice(end);
      if (setter) setter.call(el, next);
      else el.value = next;
      const position = start + text.length;
      try { el.setSelectionRange(position, position); } catch (ignored) { /* ignore */ }
      fire(el, new InputEvent("input", {
        bubbles: true, composed: true, inputType: "insertText", data: text
      }));
      return { tag: el.tagName, id: el.id || "", valueLength: el.value.length };
    }

    if (el.isContentEditable) {
      let ok = false;
      try { ok = document.execCommand("insertText", false, text); } catch (ignored) { ok = false; }
      if (!ok) {
        el.textContent = (el.textContent || "") + text;
        fire(el, new InputEvent("input", {
          bubbles: true, composed: true, inputType: "insertText", data: text
        }));
      }
      return { tag: el.tagName, id: el.id || "", contentEditable: true, textLength: (el.innerText || "").length };
    }

    throw new Error("focused element does not accept text (tag=" + el.tagName + ")");
  }

  function codeFor(key) {
    if (/^[a-z]$/i.test(key)) return "Key" + key.toUpperCase();
    if (/^[0-9]$/.test(key)) return "Digit" + key;
    const map = {
      " ": "Space", "Enter": "Enter", "Escape": "Escape", "Tab": "Tab",
      "Backspace": "Backspace", "Delete": "Delete", "ArrowUp": "ArrowUp",
      "ArrowDown": "ArrowDown", "ArrowLeft": "ArrowLeft", "ArrowRight": "ArrowRight",
      "Home": "Home", "End": "End", "PageUp": "PageUp", "PageDown": "PageDown"
    };
    return map[key] || "";
  }

  function pressKey(shortcut) {
    const parts = String(shortcut || "").split("+").map((part) => part.trim()).filter(Boolean);
    let main = parts.pop() || "";
    const modifiers = new Set(parts.map((part) => part.toLowerCase()));
    const aliases = {
      "space": " ", "esc": "Escape", "return": "Enter", "del": "Delete",
      "control": "Control", "ctrl": "Control", "cmd": "Meta", "meta": "Meta"
    };
    const aliasKey = main.toLowerCase();
    if (aliases[aliasKey] && !(main.length === 1)) main = aliases[aliasKey];
    const init = {
      key: main,
      code: codeFor(main),
      bubbles: true,
      cancelable: true,
      composed: true,
      ctrlKey: modifiers.has("ctrl") || modifiers.has("control"),
      altKey: modifiers.has("alt"),
      shiftKey: modifiers.has("shift"),
      metaKey: modifiers.has("meta") || modifiers.has("cmd")
    };
    const target = document.activeElement || document.body;

    if ((init.ctrlKey || init.metaKey) && main.toLowerCase() === "a") {
      if (target && typeof target.select === "function") {
        try { target.select(); } catch (ignored) { /* ignore */ }
      } else if (target && target.isContentEditable) {
        const range = document.createRange();
        range.selectNodeContents(target);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
      }
    }

    const notPrevented = fire(target, new KeyboardEvent("keydown", init));
    if (main.length === 1) fire(target, new KeyboardEvent("keypress", init));
    fire(target, new KeyboardEvent("keyup", init));

    if (main === "Enter" && notPrevented && target && target.form) {
      try {
        if (typeof target.form.requestSubmit === "function") target.form.requestSubmit();
        else target.form.submit();
      } catch (ignored) { /* ignore */ }
    }
    return { key: main, tag: target.tagName || null, prevented: !notPrevented };
  }

  function findScrollable(el) {
    let node = el;
    while (node && node !== document.body && node !== document.documentElement) {
      const style = getComputedStyle(node);
      const scrollableY = /(auto|scroll)/.test(style.overflowY) && node.scrollHeight > node.clientHeight + 1;
      const scrollableX = /(auto|scroll)/.test(style.overflowX) && node.scrollWidth > node.clientWidth + 1;
      if (scrollableY || scrollableX) return node;
      node = node.parentElement;
    }
    return null;
  }

  function scrollByAmount(direction, amount) {
    const dx = direction === "left" ? -amount : direction === "right" ? amount : 0;
    const dy = direction === "up" ? -amount : direction === "down" ? amount : 0;
    let target = null;
    if (lastX !== null && lastY !== null) {
      target = findScrollable(document.elementFromPoint(lastX, lastY));
    }
    if (target) target.scrollBy({ left: dx, top: dy, behavior: "auto" });
    else window.scrollBy({ left: dx, top: dy, behavior: "auto" });
    return {
      scrollX: window.scrollX,
      scrollY: window.scrollY,
      target: target ? target.tagName : "window"
    };
  }

  function drag(fx, fy, tx, ty) {
    const el = document.elementFromPoint(fx, fy) || document.documentElement;
    lastX = tx;
    lastY = ty;
    const downPointer = pointerEvent("pointerdown", fx, fy, 0, 1);
    if (downPointer) fire(el, downPointer);
    fire(el, mouseEvent("mousedown", fx, fy, 0, 1, 1));
    const steps = 12;
    for (let i = 1; i <= steps; i++) {
      const x = fx + ((tx - fx) * i) / steps;
      const y = fy + ((ty - fy) * i) / steps;
      const movePointer = pointerEvent("pointermove", x, y, 0, 1);
      if (movePointer) fire(document, movePointer);
      fire(document, mouseEvent("mousemove", x, y, 0, 1, 1));
    }
    const upPointer = pointerEvent("pointerup", tx, ty, 0, 0);
    if (upPointer) fire(document, upPointer);
    fire(document, mouseEvent("mouseup", tx, ty, 0, 0, 1));
    return { from: [fx, fy], to: [tx, ty] };
  }

  function moveTo(x, y) {
    lastX = x;
    lastY = y;
    const el = document.elementFromPoint(x, y) || document.documentElement;
    const movePointer = pointerEvent("pointermove", x, y, 0, 0);
    if (movePointer) fire(el, movePointer);
    fire(el, mouseEvent("mousemove", x, y, 0, 0, 1));
    return { x: x, y: y, tag: el.tagName || null };
  }

  function probePoint(x, y) {
    return describe(document.elementFromPoint(x, y));
  }

  function probeFocused() {
    return describe(document.activeElement);
  }

  async function handle(cmd, args) {
    switch (cmd) {
      case "viewport":
        return viewport();
      case "click":
        return clickAt(args.x, args.y, args.button || "left", args.clicks || 1);
      case "type":
        return typeText(args.text || "");
      case "key":
        return pressKey(args.key || "");
      case "scroll":
        return scrollByAmount(args.direction || "down", args.amount || 400);
      case "drag":
        return drag(args.from_x, args.from_y, args.to_x, args.to_y);
      case "move":
        return moveTo(args.x, args.y);
      case "probe_point":
        return probePoint(args.x, args.y);
      case "probe_focused":
        return probeFocused();
      case "ping":
        return { pong: true };
      default:
        throw new Error("unknown content command: " + cmd);
    }
  }

  browser.runtime.onMessage.addListener((message) => {
    if (!message || !message.cmd) return Promise.resolve({ error: "empty command" });
    return handle(message.cmd, message.args || {});
  });
})();
