import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
# Seed/cleanup TEST device with secondary_ips for UI test iter169 (usage: python3 seed_ui_iter169.py seed|clean)
import os
import sys
from datetime import datetime, timezone

from pymongo import MongoClient

for line in open(f"{_ROOT}/backend/.env"):
    if "=" in line:
        k, v = line.strip().split("=", 1)
        os.environ.setdefault(k, v.strip('"'))
db = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
CID = "da3d6e40-b3e5-4d46-9787-dde328a3aa36"
IP = "10.169.77.13"
NOW = datetime.now(timezone.utc).isoformat()

if sys.argv[1] == "seed":
    db.devices.insert_one({"id": "TEST_ui169_dev", "client_id": CID, "name": "TEST_UI169_Switch", "ip_address": IP,
                           "device_type": "switch", "created_at": NOW, "status": "online"})
    db.managed_devices.insert_one({"id": "TEST_ui169_md", "client_id": CID, "name": "TEST_UI169_Switch", "ip": IP, "ip_address": IP,
                                   "device_type": "switch", "mac": "02:69:77:00:00:13", "ip_static": True, "ip_mode": "static",
                                   "secondary_ips": [{"ip": "10.169.78.109", "subnet": "10.169.78.0/24", "vlan": "1", "mode": "dhcp",
                                                      "first_seen": NOW, "last_seen": NOW}]})
    print("seeded")
else:
    print(db.devices.delete_many({"id": "TEST_ui169_dev"}).deleted_count,
          db.managed_devices.delete_many({"id": "TEST_ui169_md"}).deleted_count,
          db.alerts.delete_many({"client_id": CID, "device_id": "TEST_ui169_md"}).deleted_count,
          db.alerts.delete_many({"client_id": CID, "device_ip": {"$in": [IP, "10.169.78.109"]}}).deleted_count)
