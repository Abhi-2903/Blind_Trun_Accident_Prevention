import json
import os
import time
import config

LEVEL_CODE = {"SAFE": 0, "CAUTION": 1, "DANGER": 2}
SIDE_A_MOTIONS = ("ROAD: DOWN", "ROAD: RIGHT", "TOWARD CAMERA")

ADVICE = {
    "DANGER": "COLLISION RISK! Slow down and stop immediately.",
    "CAUTION": "Blind turn ahead. Slow down, a vehicle may be coming from the other side.",
    "SAFE": "All clear.",
}


def side_of(track):
    """Gaadi kaunsi taraf se aa rahi hai: 'A' ya 'B' (direction se)."""
    d = track.get("direction")
    if d is None:
        return None
    return "A" if d["motion"] in SIDE_A_MOTIONS else "B"


def vehicle_info(t):
    d, r, sp = t.get("direction"), t.get("roi"), t.get("speed_kmh")
    return {
        "id": t["id"],
        "type": t["class_name"],
        "speed_kmh": round(sp) if sp is not None else None,
        "direction": d["label"] if d else None,
        "side": side_of(t),
        "zone_state": r["state"] if r else None,
    }


def make_message(me_id, me_track, other_id, other_track, level, pair):
    msg = {
        "to_vehicle_id": me_id,
        "level": level,
        "level_code": LEVEL_CODE[level],
        "advice": ADVICE[level],
    }
    if me_track is not None:
        msg["you"] = vehicle_info(me_track)
    if other_id is not None:
        msg["other_vehicle"] = vehicle_info(other_track) if other_track is not None else {"id": other_id}
    if pair is not None and pair["ttc"] is not None:
        msg["ttc_s"] = round(pair["ttc"], 1)
        msg["gap_m"] = round(pair["gap_m"], 1)
    return msg


class AlertPublisher:
    def __init__(self, fps):
        self.fps = fps
        self.last_level = None
        self.last_sent_frame = -10**9
        self.warned_ids = set()     # jin gaadiyon ko warning ja chuki hai (all-clear ke liye)
        self.events = []

        os.makedirs(os.path.dirname(config.ALERT_LOG), exist_ok=True)
        self.file = open(config.ALERT_LOG, "w")

        self.mqtt = None
        if config.MQTT_ENABLED:
            import paho.mqtt.client as mqtt
            try:
                self.mqtt = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
            except AttributeError:          # purana paho version
                self.mqtt = mqtt.Client()
            self.mqtt.connect(config.MQTT_HOST, config.MQTT_PORT)
            self.mqtt.loop_start()
            print("[alerts] MQTT connected:", config.MQTT_HOST, config.MQTT_TOPIC)

    def _messages(self, tracks, warn):
        level, worst = warn["level"], warn["worst"]
        by_id = {t["id"]: t for t in tracks}
        msgs, pair_ids = [], set()

        if level in ("DANGER", "CAUTION"):
            # Jodi ki dono gaadiyon ko alag-alag message
            if worst is not None:
                a, b = worst["ids"]
                pair_ids = {a, b}
                for me, other in ((a, b), (b, a)):
                    msgs.append(make_message(me, by_id.get(me), other, by_id.get(other), level, worst))
            # Blind turn ke paas baaki gaadiyan
            for t in tracks:
                r = t.get("roi")
                if t["id"] not in pair_ids and r and r["state"] in ("APPROACHING", "INSIDE"):
                    msgs.append(make_message(t["id"], t, None, None, "CAUTION", None))
            self.warned_ids |= {m["to_vehicle_id"] for m in msgs}

        elif level == "SAFE":
            # All-clear: jinhe pehle warning gayi thi
            msgs = [make_message(i, by_id.get(i), None, None, "SAFE", None)
                    for i in sorted(self.warned_ids)]
            self.warned_ids.clear()

        return msgs

    def update(self, frame_number, tracks, warn):
        """Level badle to turant, warna DANGER har 0.2 s, CAUTION har 1 s par bhejo."""
        level = warn["level"]
        gap = {"DANGER": 0.2, "CAUTION": 1.0}.get(level)
        due = gap is not None and (frame_number - self.last_sent_frame) >= gap * self.fps
        changed = level != self.last_level
        if not changed and not due:
            return
        self.last_level = level
        self.last_sent_frame = frame_number

        msgs = self._messages(tracks, warn)
        if not msgs:
            return

        worst = warn["worst"]
        event = {
            "zone": config.ZONE_ID,
            "frame": frame_number,
            "time_s": round(frame_number / self.fps, 2),
            "level": level,
            "ttc_s": round(worst["ttc"], 1) if worst and worst["ttc"] is not None else None,
            "gap_m": round(worst["gap_m"], 1) if worst else None,
            "messages": msgs,
        }

        line = json.dumps(event, separators=(",", ":"))
        self.file.write(line + "\n")
        self.file.flush()
        self.events.append(event)

        if self.mqtt is not None:
            self.mqtt.publish(config.MQTT_TOPIC, line, qos=1)
            for m in msgs:      # har gaadi ke liye alag topic
                self.mqtt.publish(f"{config.MQTT_TOPIC}/vehicle/{m['to_vehicle_id']}",
                                  json.dumps(m, separators=(",", ":")), qos=1)

        ids = [m["to_vehicle_id"] for m in msgs]
        print(f"[alerts] frame {frame_number}: {level} -> vehicles {ids} ({len(line.encode())} bytes)")

    def close(self):
        self.file.close()
        with open(config.ALERT_JSON, "w") as f:
            json.dump({"zone": config.ZONE_ID, "total_events": len(self.events),
                       "events": self.events}, f, indent=2)
        print(f"[alerts] {len(self.events)} events saved -> {config.ALERT_JSON}")
        if self.mqtt is not None:
            self.mqtt.loop_stop()