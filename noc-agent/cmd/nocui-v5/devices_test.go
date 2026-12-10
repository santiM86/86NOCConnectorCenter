package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"
)

func TestFetchAllDevicesPagesWithHeaderToken(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/agent/devices" || r.Header.Get("X-Agent-Token") != "tok" || r.URL.Query().Get("token") != "" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		p, _ := strconv.Atoi(r.URL.Query().Get("page"))
		items := []Device{{IP: "10.0.0." + strconv.Itoa(p), Status: "online"}}
		_ = json.NewEncoder(w).Encode(devicesPage{Items: items, Page: p, Pages: 3, Total: 3})
	}))
	defer srv.Close()
	got, err := fetchAllDevices(srv.URL+"/", "tok")
	if err != nil || len(got) != 3 || got[2].IP != "10.0.0.3" {
		t.Fatalf("got %v err %v", got, err)
	}
	if _, err := fetchAllDevices(srv.URL, "wrong"); err == nil {
		t.Fatal("token sbagliato: atteso errore")
	}
}
