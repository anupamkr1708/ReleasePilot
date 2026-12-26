const list = { starter: 900, team: 4900 };
const value = (id) => document.getElementById(id).value;
const plan = () => document.querySelector("input[name=plan]:checked")?.value;
document.getElementById("review").addEventListener("click", () => {
  document.getElementById("quoted").textContent = String(list[plan()] ?? "");
  document.getElementById("step2").hidden = false;
});
document.getElementById("confirm").addEventListener("click", async () => {
  const response = await fetch("/v1/subscriptions", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ account: value("account"), plan: plan(), po_reference: value("po") }),
  });
  document.getElementById("state").textContent = response.ok ? "active" : "failed";
});
