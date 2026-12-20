import json

with open("/examples/data.json") as f:
    data = json.load(f)
print(data["name"], len(data["tags"]))
