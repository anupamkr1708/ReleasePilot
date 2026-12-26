const reference = new URLSearchParams(location.search).get("ref");
document.getElementById("reserve").addEventListener("submit", async (event) => {
  event.preventDefault();
  const body = {
    sku: document.getElementById("sku").value,
    units: Number(document.getElementById("units").value),
    reference,
  };
  const response = await fetch("/api/reservations", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = response.ok ? await response.json() : null;
  document.getElementById("reserved").textContent = data ? String(data.units) : "failed";
  document.getElementById("remaining").textContent = data ? String(data.remaining) : "failed";
});
