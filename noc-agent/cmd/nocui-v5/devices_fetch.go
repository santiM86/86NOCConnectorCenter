package main

// Elenco dispositivi dal Center (GET /api/agent/devices), senza dipendenze Windows: testabile ovunque.

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"
)

type Device struct {
	IP         string  `json:"ip"`
	Name       string  `json:"name,omitempty"`
	Status     string  `json:"status"` // online / offline / pending
	LastPollAt string  `json:"last_poll_at,omitempty"`
	LatencyMs  float64 `json:"latency_ms,omitempty"`
	DeviceType string  `json:"device_type,omitempty"`
}

// fetchAllDevices scarica tutte le pagine di /api/agent/devices. Token nell'header, mai nell'indirizzo:
// il Center restituisce solo i dispositivi del cliente di questo agent.
func fetchAllDevices(backendURL, token string) ([]Device, error) {
	base := strings.TrimRight(backendURL, "/") + "/api/agent/devices?size=200&page="
	hdr := map[string]string{"X-Agent-Token": token}
	all := []Device{}
	for page := 1; page <= 100; page++ {
		res, err := httpGetJSONHeaders[devicesPage](base+strconv.Itoa(page), hdr, 10*time.Second)
		if err != nil {
			return nil, err
		}
		all = append(all, res.Items...)
		if page >= res.Pages || len(res.Items) == 0 {
			break
		}
	}
	return all, nil
}

// devicesPage è la risposta di GET /api/agent/devices.
type devicesPage struct {
	Items []Device `json:"items"`
	Page  int      `json:"page"`
	Pages int      `json:"pages"`
	Total int      `json:"total"`
}

// httpGetJSONHeaders è come httpGetJSON ma con header (es. X-Agent-Token).
func httpGetJSONHeaders[T any](url string, headers map[string]string, timeout time.Duration) (T, error) {
	var zero T
	req, err := http.NewRequest(http.MethodGet, url, nil)
	if err != nil {
		return zero, err
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := (&http.Client{Timeout: timeout}).Do(req)
	if err != nil {
		return zero, err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		body, _ := io.ReadAll(resp.Body)
		return zero, fmt.Errorf("HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(body)))
	}
	var out T
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return zero, err
	}
	return out, nil
}
