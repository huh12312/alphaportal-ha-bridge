import json, sys
rows = [s for s in json.load(sys.stdin) if "school_bus" in s["entity_id"] or "alphaportal" in s["entity_id"]]
for s in sorted(rows, key=lambda s: s["entity_id"]):
    a = s["attributes"]
    extra = {k: a[k] for k in ("latitude", "longitude", "source", "source_type", "unit_of_measurement", "friendly_name") if k in a}
    print("  %-46s %-31s %s" % (s["entity_id"], str(s["state"])[:30], extra))
print(len(rows), "entities")
