// Robot records (life cycle, sale, customer, warranty), warranty claims and
// the robot timeline. Uses the helpers admin.js shares as window.HA.
// Every value goes into the page as text (never as HTML).
(function () {
  "use strict";
  var HA = window.HA;
  if (!HA) return;
  var el = HA.el, status = HA.status, when = HA.when, table = HA.table, post = HA.post, get = HA.get;
  var $ = function (id) { return document.getElementById(id); };
  var TZ = "Asia/Kolkata";

  var ROBOT_STATUS = { in_production: "In production", qc_passed: "QC passed", in_stock: "In stock",
                       sold: "Sold", in_service: "In service / repair", retired: "Retired" };
  var CLAIM_STATUS = { open: "Open", diagnosing: "Diagnosing", waiting_parts: "Waiting for parts",
                       repaired: "Repaired", closed: "Closed", rejected: "Rejected" };
  var CLAIM_KIND = { open: "serious", diagnosing: "warning", waiting_parts: "warning",
                     repaired: "good", closed: "none", rejected: "none" };
  var CATEGORIES = ["mechanical", "electrical", "software", "other"];
  var TEAMS = ["mechanical", "electrical", "software", "support"];
  var DECISION = { covered: "Covered by warranty", not_covered: "Not covered (paid repair)",
                   pending: "Decision pending" };
  var claims = [];
  var current = null;           // open claim id

  function cap(s) { return s ? s.charAt(0).toUpperCase() + s.slice(1) : ""; }
  function day(iso) {
    if (!iso) return "–";
    return new Date(iso + "T00:00:00").toLocaleDateString("en-IN",
      { day: "numeric", month: "short", year: "numeric" });
  }
  function todayIso() { return new Date().toLocaleDateString("en-CA", { timeZone: TZ }); }
  function editing(on) { HA.state.editing = !!on; }

  function statusLabel(s) {
    return s ? el("span", { text: ROBOT_STATUS[s] || s }) : el("span", { cls: "muted", text: "Not set" });
  }
  function warrantyBadge(w, short) {
    if (!w || w.state === "none") return status("none", short ? "Not sold" : "Not started (no sale date)");
    if (w.state === "upcoming") return status("none", "Starts " + day(w.start));
    if (w.state === "expired") return status("critical", (short ? "Expired " : "Expired on ") + day(w.end));
    var soon = w.days_left !== null && w.days_left <= 30;
    return status(soon ? "warning" : "good", (short ? "Until " : "In warranty until ") + day(w.end) +
                  (soon ? " (" + w.days_left + " d)" : ""));
  }
  function priceLabel(plan, short) {
    if (!plan) return el("span", { cls: "muted", text: "–" });
    var text = "₹" + plan.price_inr + (short ? " → ₹" + plan.credit_inr + " / " + plan.days + " d"
      : " for ₹" + plan.credit_inr + " of ChatGPT usage, " + plan.days + " days");
    return el("span", null, [text, plan.custom ? el("span", { cls: "badge", text: "custom" }) : null]);
  }
  function standard() { return (HA.state.summary || {}).standard_plan || {}; }

  function claimStatus(s) { return status(CLAIM_KIND[s] || "none", CLAIM_STATUS[s] || s); }
  function select(id, options, value, labels) {
    var s = el("select", { id: id });
    options.forEach(function (o) {
      var opt = el("option", { value: o, text: labels ? (labels[o] || cap(o)) : cap(o) });
      if (o === value) opt.selected = true;
      s.appendChild(opt);
    });
    return s;
  }
  function field(form, label, input, wide) {
    var l = el("label", wide ? { cls: "wide" } : null, [label, input]);
    form.appendChild(l);
    return input;
  }
  function input(id, value, attrs) {
    var i = el("input", Object.assign({ id: id }, attrs || {}));
    i.value = value === null || value === undefined ? "" : value;
    return i;
  }
  function errorLine() { var e = el("span", { cls: "small" }); e.style.color = "var(--critical)"; return e; }

  // ── robot page: record, claims, timeline ────────────────────────────────
  function robotSection(box, r) {
    var wrap = el("div");
    wrap.appendChild(el("h3", { text: "Record" }));
    var dl = el("dl", { cls: "facts" });
    function fact(k, v) { dl.appendChild(el("dt", { text: k })); dl.appendChild(el("dd", null, [v])); }
    fact("Status", statusLabel(r.status));
    fact("Warranty", warrantyBadge(r.warranty));
    if (r.warranty && r.warranty.start)
      fact("Warranty period", day(r.warranty.start) + " – " + day(r.warranty.end) +
           " (" + r.warranty.months + " months)");
    fact("Price", el("span", null, [priceLabel(r.plan),
      r.plan && !r.plan.custom ? el("span", { cls: "muted small", text: "  (standard plan)" }) : null]));
    fact("Hardware revision", r.hw_revision || "–");
    fact("Build date", day(r.build_date));
    fact("Sale date", day(r.sale_date));
    fact("Customer", [r.customer_name, r.customer_city].filter(Boolean).join(", ") || "–");
    fact("Phone", r.customer_phone || "–");
    fact("Email", r.customer_email || "–");
    wrap.appendChild(dl);
    var actions = el("div", { cls: "row-actions" });
    var edit = el("button", { cls: "ghost", type: "button", text: "Edit record" });
    var newClaim = el("button", { cls: "ghost", type: "button", text: "+ New claim for this robot" });
    actions.appendChild(edit); actions.appendChild(newClaim);
    wrap.appendChild(actions);
    edit.addEventListener("click", function () { actions.replaceWith(recordForm(r)); });
    newClaim.addEventListener("click", function () {
      HA.show("claims"); openNewClaim(r.robot_id);
    });

    wrap.appendChild(el("h3", { text: "Claims" }));
    var claimsBox = el("div", null, [el("p", { cls: "muted small", text: "Loading…" })]);
    wrap.appendChild(claimsBox);
    wrap.appendChild(el("h3", { text: "Timeline" }));
    var tl = el("div", null, [el("p", { cls: "muted small", text: "Loading…" })]);
    wrap.appendChild(tl);

    // put the record right under the robot's details, before usage
    var facts = box.querySelector(".row-actions");
    if (facts && facts.parentNode) facts.parentNode.appendChild(wrap); else box.appendChild(wrap);

    get("/admin/api/claims?robot_id=" + encodeURIComponent(r.robot_id)).then(function (list) {
      claimsBox.textContent = "";
      if (!list || !list.length) { claimsBox.appendChild(el("p", { cls: "muted small", text: "No claims." })); return; }
      var t = el("table");
      table(t, claimCols.filter(function (c) { return c.title !== "Robot" && c.title !== "Customer"; }),
            list, function (c) { HA.show("claims"); openClaim(c.id); });
      claimsBox.appendChild(el("div", { cls: "table-wrap" }, [t]));
    });
    get("/admin/api/robots/" + encodeURIComponent(r.robot_id) + "/timeline").then(function (items) {
      tl.textContent = "";
      if (!items || !items.length) { tl.appendChild(el("p", { cls: "muted small", text: "Nothing yet." })); return; }
      var t = el("table");
      table(t, [{ title: "When", render: function (x) { return when(x.at); } },
                { title: "What", render: function (x) { return x.text; } },
                { title: "By", render: function (x) { return x.by || "–"; } }], items.slice(0, 100));
      tl.appendChild(el("div", { cls: "table-wrap" }, [t]));
    });
  }

  function recordForm(r) {
    editing(true);
    var form = el("form", { cls: "form-grid" });
    var st = field(form, "Status", select("rec-status", [""].concat(Object.keys(ROBOT_STATUS)),
                   r.status || "", Object.assign({ "": "Not set" }, ROBOT_STATUS)));
    var hw = field(form, "Hardware revision", input("rec-hw", r.hw_revision, { maxlength: "20" }));
    var bd = field(form, "Build date", input("rec-build", r.build_date, { type: "date" }));
    var sd = field(form, "Sale date", input("rec-sale", r.sale_date, { type: "date" }));
    var ws = field(form, "Warranty start (if not sale date)", input("rec-wstart", r.warranty_start, { type: "date" }));
    var wm = field(form, "Warranty months", input("rec-wmonths",
                   r.warranty_months === null || r.warranty_months === undefined ? "" : r.warranty_months,
                   { type: "number", min: "0", max: "120", placeholder: "12" }));
    var sp = standard();
    var pr = field(form, "Price (₹) – empty = standard", input("rec-price", r.price_inr,
                   { type: "number", min: "1", max: "100000", step: "1", placeholder: String(sp.price_inr || "") }));
    var pc = field(form, "ChatGPT credit (₹)", input("rec-pcredit", r.plan_credit_inr,
                   { type: "number", min: "1", max: "100000", step: "1", placeholder: String(sp.credit_inr || "") }));
    var pd = field(form, "Valid for (days)", input("rec-pdays", r.plan_days,
                   { type: "number", min: "1", max: "366", step: "1", placeholder: String(sp.days || "") }));
    var cn = field(form, "Customer name", input("rec-cname", r.customer_name, { maxlength: "80" }));
    var cc = field(form, "Customer city", input("rec-ccity", r.customer_city, { maxlength: "60" }));
    var cp = field(form, "Customer phone", input("rec-cphone", r.customer_phone, { maxlength: "20", type: "tel" }));
    var ce = field(form, "Customer email", input("rec-cemail", r.customer_email, { maxlength: "200", type: "email" }));
    var save = el("button", { cls: "primary", type: "submit", text: "Save record" });
    var cancel = el("button", { cls: "link", type: "button", text: "Cancel" });
    var err = errorLine();
    form.appendChild(el("p", { cls: "muted small wide", text: "Setting a sale date marks a robot still in the " +
      "factory as Sold. Warranty runs from the sale date unless a warranty start is set; default 12 months. " +
      "Price, credit and days apply to this robot's next recharges only; leave them empty for the standard plan." }));
    form.appendChild(el("div", { cls: "wide" }, [save, " ", cancel, " ", err]));
    cancel.addEventListener("click", function () { editing(false); HA.renderDetail(); });
    form.addEventListener("submit", function (e) {
      e.preventDefault(); save.disabled = true; err.textContent = "";
      var body = {
        hw_revision: hw.value.trim(), build_date: bd.value, sale_date: sd.value,
        warranty_start: ws.value, warranty_months: wm.value === "" ? "" : Number(wm.value),
        customer_name: cn.value, customer_city: cc.value, customer_phone: cp.value.trim(),
        customer_email: ce.value.trim(),
        price_inr: pr.value === "" ? "" : Number(pr.value),
        plan_credit_inr: pc.value === "" ? "" : Number(pc.value),
        plan_days: pd.value === "" ? "" : Number(pd.value)
      };
      // only send the status when it was changed, so a new sale date can mark the robot Sold
      if (st.value !== (r.status || "")) body.status = st.value;
      post("/admin/api/robots/" + encodeURIComponent(r.robot_id) + "/record", body).then(function (res) {
        save.disabled = false;
        if (res.status !== 200) { err.textContent = res.data.error || "Could not save."; return; }
        editing(false); HA.load();
      });
    });
    return form;
  }

  // ── claims tab ──────────────────────────────────────────────────────────
  var claimCols = [
    { title: "Claim", render: function (c) { return el("b", { text: c.number }); } },
    { title: "Reported", render: function (c) { return day(c.reported_on); } },
    { title: "Robot", render: function (c) {
        return el("span", null, [el("b", { text: c.robot_id }),
          c.model ? el("span", { cls: "muted", text: " · " + c.model }) : null]); } },
    { title: "Customer", render: function (c) { return c.customer_name || "–"; } },
    { title: "Problem", render: function (c) { return c.title; } },
    { title: "Category", render: function (c) { return cap(c.category); } },
    { title: "Status", render: function (c) { return claimStatus(c.status); } },
    { title: "Team", render: function (c) { return c.assigned_team ? cap(c.assigned_team) : "–"; } },
    { title: "Warranty", render: function (c) {
        return c.warranty_decision === "covered" ? status("good", "Covered")
             : c.warranty_decision === "not_covered" ? status("critical", "Not covered")
             : status("none", "Pending"); } }
  ];

  function renderClaims() {
    var f = $("claim-status").value, team = $("claim-team").value;
    var q = $("claim-search").value.trim().toLowerCase();
    var rows = claims.filter(function (c) {
      if (f === "open" && (c.status === "closed" || c.status === "rejected")) return false;
      if (f === "open_only" && c.status !== "open") return false;
      if (f && f !== "open" && f !== "open_only" && c.status !== f) return false;
      if (team === "none" && c.assigned_team) return false;
      if (team && team !== "none" && c.assigned_team !== team) return false;
      return !q || [c.robot_id, c.customer_name, c.title, c.number].some(function (v) {
        return (v || "").toLowerCase().indexOf(q) >= 0; });
    });
    $("claims").hidden = rows.length === 0;
    $("claims-empty").hidden = rows.length > 0;
    table($("claims"), claimCols, rows, function (c) { openClaim(c.id); },
          function (c) { return c.id === current; });
  }

  function load() {
    return get("/admin/api/claims").then(function (list) {
      if (!list) return;
      claims = list;
      renderClaims();
      if (current && !HA.state.editing) openClaim(current, true);
    });
  }

  function openNewClaim(robotId) {
    editing(true);
    var box = $("claim-form-box"); box.textContent = ""; box.hidden = false;
    box.appendChild(el("div", { cls: "card-head" }, [el("h2", { text: "New warranty / service claim" })]));
    var form = el("form", { cls: "form-grid" });
    var robots = HA.state.robots.filter(function (r) { return r.listed; });
    var rs = el("select", { id: "nc-robot" });
    robots.forEach(function (r) {
      var o = el("option", { value: r.robot_id, text: r.robot_id + (r.model ? " · " + r.model : "") +
        (r.customer_name ? " – " + r.customer_name : "") });
      if (r.robot_id === robotId) o.selected = true;
      rs.appendChild(o);
    });
    field(form, "Robot", rs);
    var rep = field(form, "Reported on", input("nc-date", todayIso(), { type: "date" }));
    var cat = field(form, "Category", select("nc-cat", CATEGORIES, "mechanical"));
    var team = field(form, "Assign to", select("nc-team", [""].concat(TEAMS), "",
                     { "": "Not yet", mechanical: "Mechanical", electrical: "Electrical",
                       software: "Software", support: "Support" }));
    var title = field(form, "Problem (short)", input("nc-title", "", { maxlength: "120", required: "required",
                      placeholder: "e.g. Left arm servo not moving" }), true);
    var desc = el("textarea", { id: "nc-desc", rows: "4", maxlength: "2000",
                                placeholder: "What the customer reports, when it happens, what was tried" });
    field(form, "Details", desc, true);
    var wInfo = el("p", { cls: "small wide" });
    form.appendChild(wInfo);
    function showWarranty() {
      var r = robots.filter(function (x) { return x.robot_id === rs.value; })[0];
      wInfo.textContent = "";
      if (r) wInfo.appendChild(el("span", null, ["Warranty today: ", warrantyBadge(r.warranty)]));
    }
    rs.addEventListener("change", showWarranty); showWarranty();
    var save = el("button", { cls: "primary", type: "submit", text: "Open claim" });
    var cancel = el("button", { cls: "link", type: "button", text: "Cancel" });
    var err = errorLine();
    form.appendChild(el("div", { cls: "wide" }, [save, " ", cancel, " ", err]));
    box.appendChild(form);
    cancel.addEventListener("click", function () { editing(false); box.hidden = true; });
    form.addEventListener("submit", function (e) {
      e.preventDefault(); save.disabled = true; err.textContent = "";
      post("/admin/api/claims", { robot_id: rs.value, reported_on: rep.value, category: cat.value,
                                  assigned_team: team.value, title: title.value,
                                  description: desc.value }).then(function (res) {
        save.disabled = false;
        if (res.status !== 200) { err.textContent = res.data.error || "Could not open the claim."; return; }
        editing(false); box.hidden = true;
        current = res.data.claim.id;
        load().then(function () { openClaim(current); });
      });
    });
    box.scrollIntoView({ behavior: "smooth", block: "start" });
    title.focus();
  }

  function openClaim(id, quiet) {
    current = id;
    get("/admin/api/claims/" + id).then(function (d) {
      if (!d || current !== id) return;
      renderClaims();
      var c = d.claim, box = $("claim-detail");
      box.textContent = ""; box.hidden = false;
      var close = el("button", { cls: "link", type: "button", text: "Close" });
      var robotLink = el("button", { cls: "link", type: "button", text: c.robot_id + (c.model ? " · " + c.model : "") });
      box.appendChild(el("div", { cls: "detail-head" }, [el("h2", { text: c.number + " – " + c.title }),
        claimStatus(c.status), robotLink, close]));
      close.addEventListener("click", function () { current = null; box.hidden = true; renderClaims(); });
      robotLink.addEventListener("click", function () { HA.openRobot(c.robot_id); });

      var dl = el("dl", { cls: "facts" });
      function fact(k, v) { dl.appendChild(el("dt", { text: k })); dl.appendChild(el("dd", null, [v])); }
      fact("Reported", day(c.reported_on) + " · opened by " + (c.opened_by || "–") + " on " + when(c.opened));
      fact("Category", cap(c.category));
      fact("Customer", [c.customer_name, c.customer_city].filter(Boolean).join(", ") || "–");
      fact("Contact", [c.customer_phone, c.customer_email].filter(Boolean).join(" · ") || "–");
      fact("Warranty on report day", c.in_warranty === null ? status("none", "Unknown (no sale date)")
           : c.in_warranty ? status("good", "In warranty") : status("critical", "Out of warranty"));
      fact("Warranty today", warrantyBadge(d.warranty));
      if (c.description) fact("Details", el("span", { text: c.description, style: "white-space: pre-wrap" }));
      box.appendChild(dl);

      // edit
      var form = el("form", { cls: "form-grid" });
      var st = field(form, "Status", select("cl-status", Object.keys(CLAIM_STATUS), c.status, CLAIM_STATUS));
      var tm = field(form, "Assigned team", select("cl-team", [""].concat(TEAMS), c.assigned_team || "",
                     { "": "Not assigned", mechanical: "Mechanical", electrical: "Electrical",
                       software: "Software", support: "Support" }));
      var dc = field(form, "Warranty decision", select("cl-decision", Object.keys(DECISION),
                     c.warranty_decision || "pending", DECISION));
      var cost = field(form, "Repair cost (₹)", input("cl-cost", c.cost_inr, { type: "number", min: "0", step: "1" }));
      var parts = field(form, "Parts replaced", input("cl-parts", c.parts_replaced, { maxlength: "500",
                        placeholder: "e.g. Left arm servo MG996R" }), true);
      var res = el("textarea", { id: "cl-res", rows: "3", maxlength: "2000", placeholder: "What was done" });
      res.value = c.resolution || "";
      field(form, "Resolution", res, true);
      var save = el("button", { cls: "primary", type: "submit", text: "Save changes" });
      var err = errorLine();
      form.appendChild(el("div", { cls: "wide" }, [save, " ", err]));
      [st, tm, dc, cost, parts, res].forEach(function (i) {
        i.addEventListener("input", function () { editing(true); });
      });
      form.addEventListener("submit", function (e) {
        e.preventDefault(); save.disabled = true; err.textContent = "";
        post("/admin/api/claims/" + c.id, { status: st.value, assigned_team: tm.value,
             warranty_decision: dc.value, cost_inr: cost.value === "" ? "" : Number(cost.value),
             parts_replaced: parts.value, resolution: res.value }).then(function (r) {
          save.disabled = false;
          if (r.status !== 200) { err.textContent = r.data.error || "Could not save."; return; }
          editing(false); load(); HA.load();
        });
      });
      box.appendChild(form);

      // comment
      var cform = el("form", { cls: "form-grid" });
      var ct = el("textarea", { id: "cl-comment", rows: "2", maxlength: "1000",
                                placeholder: "Add a note for the team (diagnosis, call with customer, …)" });
      ct.addEventListener("input", function () { editing(!!ct.value); });
      field(cform, "Add a note", ct, true);
      var add = el("button", { cls: "ghost", type: "submit", text: "Add note" });
      var cerr = errorLine();
      cform.appendChild(el("div", { cls: "wide" }, [add, " ", cerr]));
      cform.addEventListener("submit", function (e) {
        e.preventDefault();
        if (!ct.value.trim()) return;
        add.disabled = true;
        post("/admin/api/claims/" + c.id, { comment: ct.value }).then(function (r) {
          add.disabled = false;
          if (r.status !== 200) { cerr.textContent = r.data.error || "Could not add."; return; }
          editing(false); openClaim(c.id, true);
        });
      });
      box.appendChild(cform);

      box.appendChild(el("h3", { text: "History" }));
      var t = el("table");
      table(t, [{ title: "When", render: function (x) { return when(x.at); } },
                { title: "By", render: function (x) { return x.by || "–"; } },
                { title: "What", render: function (x) {
                    var s = el("span", { text: x.text }); s.style.whiteSpace = "pre-wrap"; return s; } }],
            d.events.slice().reverse());
      box.appendChild(el("div", { cls: "table-wrap" }, [t]));
      if (!quiet) box.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }

  ["claim-status", "claim-team"].forEach(function (id) { $(id).addEventListener("change", renderClaims); });
  $("claim-search").addEventListener("input", renderClaims);
  $("claim-new").addEventListener("click", function () { openNewClaim(null); });

  window.HR = { load: load, statusLabel: statusLabel, warrantyBadge: warrantyBadge, priceLabel: priceLabel,
                robotSection: robotSection };
})();
