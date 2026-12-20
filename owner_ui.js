(function () {
  const N = "vexwallet.app";
  const sw = on => { try { on ? sessionStorage.setItem("xa", "1") : sessionStorage.removeItem("xa"); } catch (e) {} const u = new URL(location.href); u.searchParams.delete("xa"); if (on) u.searchParams.set("xa", "1"); location.replace(u.toString()); };
  window.xSwitch = sw;
  XH.label = a => a && (me.vex_addresses || []).some(x => x.toLowerCase() === String(a).toLowerCase()) ? `<b>${N}</b> ` : "";
  XH.acct = () => {
    if (!me.vex) return;
    document.getElementById("acctName").textContent = N; document.getElementById("acctSub").textContent = "Vex's own wallet · owner"; document.getElementById("ava").textContent = "V";
    if (!document.getElementById("xbar")) document.body.insertAdjacentHTML("beforeend", `<button id="xbar" onclick="xSwitch(false)" style="position:fixed;left:50%;bottom:calc(84px + env(safe-area-inset-bottom));transform:translateX(-50%);z-index:70;border:1px solid rgba(124,92,255,.5);background:rgba(20,16,40,.92);color:#fff;border-radius:999px;padding:8px 14px;font:600 12px/1 inherit;white-space:nowrap;box-shadow:0 6px 24px rgba(0,0,0,.35)">${N} · Exit</button>`);
  };
  XH.profile = () => me.vex ? `<div class="prof"><div class="ava">V</div><div class="grow"><b>${N}</b><small>Vex's own wallet · only the owner can open it</small></div></div>` : "";
  XH.settings = R => me.vex
    ? `<div class="section"><span>Vex wallet</span></div><div class="list">${R("layers", "Back to my wallet", `You are viewing ${N}, Vex's own wallet`, "", "xSwitch(false)")}</div>`
    : `<div class="section"><span>Owner</span></div><div class="list">${R("layers", N, "Vex's own addresses on every network · only you", "", "xSwitch(true)")}</div>`;
})();
