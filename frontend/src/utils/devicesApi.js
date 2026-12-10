import axios from "axios";

const URL = `${process.env.REACT_APP_BACKEND_URL}/api/devices`;
export const DEVICES_PAGE_MAX = 500;

// /api/devices è paginato (default 100, max 500): legge tutte le pagine per chi ha bisogno dell'elenco completo.
export async function fetchAllDevices(params = {}, config = {}) {
  const all = [];
  for (let page = 1; page <= 50; page += 1) {
    const r = await axios.get(URL, { ...config, params: { ...params, page, size: DEVICES_PAGE_MAX } });
    all.push(...(r.data || []));
    const pages = Number(r.headers?.["x-total-pages"] || 1);
    if (page >= pages) break;
  }
  return all;
}

export async function fetchDevicesPage(params = {}, config = {}) {
  const r = await axios.get(URL, { ...config, params });
  return { items: r.data || [], total: Number(r.headers?.["x-total-count"] || (r.data || []).length), pages: Number(r.headers?.["x-total-pages"] || 1) };
}
