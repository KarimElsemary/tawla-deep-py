from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    session,
    flash,
)
from werkzeug.security import generate_password_hash, check_password_hash

import xml.etree.ElementTree as ET
import os
import uuid
import json
from datetime import datetime, timezone
import random

app = Flask(__name__)
app.secret_key = "CHANGE_THIS_TO_A_SECRET_KEY"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
USERS_XML_PATH = os.path.join(DATA_DIR, "users.xml")
SESSIONS_XML_PATH = os.path.join(DATA_DIR, "sessions.xml")

# In-memory live game state: { session_id: game_state_dict }
game_states = {}


# -----------------------------------------------------------------------------
# XML helpers
# -----------------------------------------------------------------------------

def ensure_dir(path):
    if not os.path.exists(path):
        os.makedirs(path)


def ensure_users_xml():
    ensure_dir(DATA_DIR)
    if not os.path.exists(USERS_XML_PATH):
        root = ET.Element("users")
        tree = ET.ElementTree(root)
        tree.write(USERS_XML_PATH, encoding="utf-8", xml_declaration=True)


def ensure_sessions_xml():
    ensure_dir(DATA_DIR)
    if not os.path.exists(SESSIONS_XML_PATH):
        root = ET.Element("sessions")
        tree = ET.ElementTree(root)
        tree.write(SESSIONS_XML_PATH, encoding="utf-8", xml_declaration=True)


def load_users():
    ensure_users_xml()
    tree = ET.parse(USERS_XML_PATH)
    root = tree.getroot()
    users = []
    for user_el in root.findall("user"):
        username = user_el.findtext("username") or ""
        password_hash = user_el.findtext("password_hash") or ""
        users.append({"username": username, "password_hash": password_hash})
    return users


def save_user(username, password_hash):
    ensure_users_xml()
    tree = ET.parse(USERS_XML_PATH)
    root = tree.getroot()

    for user_el in root.findall("user"):
        if (user_el.findtext("username") or "") == username:
            ph_el = user_el.find("password_hash")
            if ph_el is None:
                ph_el = ET.SubElement(user_el, "password_hash")
            ph_el.text = password_hash
            break
    else:
        user_el = ET.SubElement(root, "user")
        u_el = ET.SubElement(user_el, "username")
        u_el.text = username
        ph_el = ET.SubElement(user_el, "password_hash")
        ph_el.text = password_hash

    tree.write(USERS_XML_PATH, encoding="utf-8", xml_declaration=True)


def find_user(username):
    for user in load_users():
        if user["username"] == username:
            return user
    return None


def reload_sessions_from_xml():
    """Force reload sessions from XML file to get latest changes (meta only)."""
    ensure_sessions_xml()
    tree = ET.parse(SESSIONS_XML_PATH)
    root = tree.getroot()
    sessions = []
    for s_el in root.findall("session"):
        sess = {
            "id": s_el.get("id") or "",
            "status": s_el.get("status") or "waiting",
            "player1": (s_el.findtext("player1") or "").strip(),
            "player2": (s_el.findtext("player2") or "").strip(),
            "currentColor": s_el.findtext("currentColor") or "white",
            "createdAt": s_el.findtext("createdAt") or "",
        }
        sessions.append(sess)
    return sessions


def load_sessions():
    return reload_sessions_from_xml()


def load_session_meta(session_id):
    """Return one session dict from sessions.xml, without heavy game state."""
    sessions = reload_sessions_from_xml()
    for s in sessions:
        if s["id"] == session_id:
            return s
    return None


# -----------------------------------------------------------------------------
# Game state helpers (Tawla 31)
# -----------------------------------------------------------------------------

def create_initial_game_state():
    """
    Tawla 31 initial setup (Egyptian 31):
    - 15 black checkers at point 5
    - 15 white checkers at point 23
    Board points are indexed 0..23.
    Movement is a race around the board, no hitting, one checker blocks a point.
    Match is first to total of 31 points scored over multiple games.
    """
    board = [{"white": 0, "black": 0} for _ in range(24)]

    # Black starts at point 5
    board[5]["black"] = 15
    # White starts at point 23
    board[23]["white"] = 15

    return {
        "turn": None,
        "phase": "opening-roll",  # opening-roll → normal → bearing-off → finished
        "dice": {
            "starterRollWhite": None,
            "starterRollBlack": None,
            "die1": None,
            "die2": None,
            "remainingMoves": [],
        },
        "board": board,
        # Score of the current game (loser checkers left)
        "scores": {"white": 0, "black": 0},
        # Checkers still on the board
        "checkersLeft": {"white": 15, "black": 15},
        # Checkers already borne off
        "checkersBorneOff": {"white": 0, "black": 0},
        # First-checker rule bookkeeping
        "firstCheckerMoved": {"white": False, "black": False},
        "firstCheckerPosition": {"white": 23, "black": 5},
        # Winner of the current game
        "winner": None,
        # Match score: first to 31 wins the match
        "gameScore": {"white": 0, "black": 0},
        "matchFinished": False,
    }


def get_black_sequence():
    """Movement sequence for black (race path)."""
    return [
        5, 4, 3, 2, 1, 0,      # 5 → 0
        11, 10, 9, 8, 7, 6,    # 11 → 6
        12, 13, 14, 15, 16, 17,
        18, 19, 20, 21, 22, 23
    ]


def get_white_sequence():
    """Movement sequence for white (opposite direction)."""
    return [
        23, 22, 21, 20, 19, 18,
        17, 16, 15, 14, 13, 12,
        6, 7, 8, 9, 10, 11,
        0, 1, 2, 3, 4, 5
    ]


# -----------------------------------------------------------------------------
# XML <gameState> write / read
# -----------------------------------------------------------------------------

def attach_gamestate_to_xml_session(s_el, game_state):
    """
    Writes a <gameState> element under <session>.
    Overwrites older <gameState> if present.
    """
    # Remove old <gameState> if exists
    old = s_el.find("gameState")
    if old is not None:
        s_el.remove(old)

    game_state_el = ET.SubElement(s_el, "gameState")
    ET.SubElement(game_state_el, "turn").text = (game_state["turn"] or "")
    ET.SubElement(game_state_el, "phase").text = game_state["phase"]

    # Dice
    dice = game_state["dice"]
    dice_el = ET.SubElement(game_state_el, "dice")
    ET.SubElement(dice_el, "starterRollWhite").text = str(dice["starterRollWhite"] or "")
    ET.SubElement(dice_el, "starterRollBlack").text = str(dice["starterRollBlack"] or "")
    ET.SubElement(dice_el, "die1").text = str(dice["die1"] or "")
    ET.SubElement(dice_el, "die2").text = str(dice["die2"] or "")
    ET.SubElement(dice_el, "remainingMoves").text = ",".join(str(x) for x in dice["remainingMoves"])

    # Board
    board_el = ET.SubElement(game_state_el, "board")
    for idx, pt in enumerate(game_state["board"]):
        ET.SubElement(
            board_el,
            "point",
            index=str(idx),
            white=str(pt["white"]),
            black=str(pt["black"]),
        )

    # Scores (this game's points)
    scores_el = ET.SubElement(game_state_el, "scores")
    ET.SubElement(scores_el, "white").text = str(game_state["scores"]["white"])
    ET.SubElement(scores_el, "black").text = str(game_state["scores"]["black"])

    # Checkers left
    cl_el = ET.SubElement(game_state_el, "checkersLeft")
    ET.SubElement(cl_el, "white").text = str(game_state["checkersLeft"]["white"])
    ET.SubElement(cl_el, "black").text = str(game_state["checkersLeft"]["black"])

    # Checkers borne off
    cbo_el = ET.SubElement(game_state_el, "checkersBorneOff")
    ET.SubElement(cbo_el, "white").text = str(game_state["checkersBorneOff"]["white"])
    ET.SubElement(cbo_el, "black").text = str(game_state["checkersBorneOff"]["black"])

    # First checker state
    fcm_el = ET.SubElement(game_state_el, "firstCheckerMoved")
    ET.SubElement(fcm_el, "white").text = str(game_state["firstCheckerMoved"]["white"])
    ET.SubElement(fcm_el, "black").text = str(game_state["firstCheckerMoved"]["black"])

    fcp_el = ET.SubElement(game_state_el, "firstCheckerPosition")
    ET.SubElement(fcp_el, "white").text = str(game_state["firstCheckerPosition"]["white"])
    ET.SubElement(fcp_el, "black").text = str(game_state["firstCheckerPosition"]["black"])

    # Match score
    game_score_el = ET.SubElement(game_state_el, "gameScore")
    ET.SubElement(game_score_el, "white").text = str(game_state["gameScore"]["white"])
    ET.SubElement(game_score_el, "black").text = str(game_state["gameScore"]["black"])

    # Winner & matchFinished
    ET.SubElement(game_state_el, "winner").text = game_state["winner"] or ""
    ET.SubElement(game_state_el, "matchFinished").text = "true" if game_state["matchFinished"] else "false"


def load_game_state_from_xml(session_id):
    """
    Load <gameState> for a given session_id from sessions.xml.
    Returns a game_state dict or None if not found.
    """
    ensure_sessions_xml()
    tree = ET.parse(SESSIONS_XML_PATH)
    root = tree.getroot()

    for s_el in root.findall("session"):
        if (s_el.get("id") or "") != session_id:
            continue

        gs_el = s_el.find("gameState")
        if gs_el is None:
            return None

        # Basic structure
        turn = gs_el.findtext("turn") or None
        phase = gs_el.findtext("phase") or "opening-roll"

        # Dice
        dice_el = gs_el.find("dice")
        dice = {
            "starterRollWhite": None,
            "starterRollBlack": None,
            "die1": None,
            "die2": None,
            "remainingMoves": [],
        }
        if dice_el is not None:
            def to_int_or_none(text):
                if text is None or text == "":
                    return None
                try:
                    return int(text)
                except ValueError:
                    return None

            dice["starterRollWhite"] = to_int_or_none(dice_el.findtext("starterRollWhite"))
            dice["starterRollBlack"] = to_int_or_none(dice_el.findtext("starterRollBlack"))
            dice["die1"] = to_int_or_none(dice_el.findtext("die1"))
            dice["die2"] = to_int_or_none(dice_el.findtext("die2"))

            rm_text = dice_el.findtext("remainingMoves") or ""
            if rm_text.strip():
                dice["remainingMoves"] = [int(x) for x in rm_text.split(",") if x.strip().isdigit()]

        # Board
        board = [{"white": 0, "black": 0} for _ in range(24)]
        board_el = gs_el.find("board")
        if board_el is not None:
            for pt_el in board_el.findall("point"):
                idx = int(pt_el.get("index", "0"))
                white_val = int(pt_el.get("white", "0"))
                black_val = int(pt_el.get("black", "0"))
                if 0 <= idx < 24:
                    board[idx]["white"] = white_val
                    board[idx]["black"] = black_val

        # Helper to parse nested ints
        def parse_two_child_ints(parent_el, default_value):
            res = {"white": default_value, "black": default_value}
            if parent_el is not None:
                try:
                    res["white"] = int(parent_el.findtext("white") or default_value)
                except ValueError:
                    res["white"] = default_value
                try:
                    res["black"] = int(parent_el.findtext("black") or default_value)
                except ValueError:
                    res["black"] = default_value
            return res

        scores_el = gs_el.find("scores")
        scores = parse_two_child_ints(scores_el, 0)

        cl_el = gs_el.find("checkersLeft")
        checkers_left = parse_two_child_ints(cl_el, 15)

        cbo_el = gs_el.find("checkersBorneOff")
        checkers_borne_off = parse_two_child_ints(cbo_el, 0)

        fcm_el = gs_el.find("firstCheckerMoved")
        first_checker_moved = {"white": False, "black": False}
        if fcm_el is not None:
            first_checker_moved["white"] = (fcm_el.findtext("white") or "").lower() == "true"
            first_checker_moved["black"] = (fcm_el.findtext("black") or "").lower() == "true"

        fcp_el = gs_el.find("firstCheckerPosition")
        first_checker_position = {"white": 23, "black": 5}
        if fcp_el is not None:
            try:
                first_checker_position["white"] = int(fcp_el.findtext("white") or 23)
            except ValueError:
                pass
            try:
                first_checker_position["black"] = int(fcp_el.findtext("black") or 5)
            except ValueError:
                pass

        gs_score_el = gs_el.find("gameScore")
        game_score = parse_two_child_ints(gs_score_el, 0)

        winner = gs_el.findtext("winner") or None
        mf_text = (gs_el.findtext("matchFinished") or "").lower()
        match_finished = mf_text == "true"

        game_state = {
            "turn": turn,
            "phase": phase,
            "dice": dice,
            "board": board,
            "scores": scores,
            "checkersLeft": checkers_left,
            "checkersBorneOff": checkers_borne_off,
            "firstCheckerMoved": first_checker_moved,
            "firstCheckerPosition": first_checker_position,
            "winner": winner,
            "gameScore": game_score,
            "matchFinished": match_finished,
        }
        return game_state

    return None


def save_session(sess):
    """
    Save or update one session entry in sessions.xml.
    If a live game_state exists in memory, also embed it in XML.
    """
    ensure_sessions_xml()
    tree = ET.parse(SESSIONS_XML_PATH)
    root = tree.getroot()

    s_el = None
    for el in root.findall("session"):
        if (el.get("id") or "") == sess["id"]:
            s_el = el
            break

    if s_el is None:
        s_el = ET.SubElement(root, "session")
        s_el.set("id", sess["id"])

    s_el.set("status", sess.get("status", "waiting"))

    def set_child(tag, value):
        child = s_el.find(tag)
        if child is None:
            child = ET.SubElement(s_el, tag)
        child.text = value

    set_child("player1", sess.get("player1", ""))
    set_child("player2", sess.get("player2", ""))
    set_child("currentColor", sess.get("currentColor", "white"))
    set_child("createdAt", sess.get("createdAt", ""))

    # Attach game state if we have it
    gs = game_states.get(sess["id"])
    if gs is not None:
        attach_gamestate_to_xml_session(s_el, gs)

    tree.write(SESSIONS_XML_PATH, encoding="utf-8", xml_declaration=True)


def find_or_create_session_for_user(username):
    """
    Quick Play matchmaking for Tawla 31:
    - Find a waiting session where player2 is empty and player1 != username
    - Join as player2, set status to active
    - Otherwise create a new waiting session with user as player1
    """
    sessions = load_sessions()

    # Try to join an existing waiting session
    for s in sessions:
        if (
            s["status"] == "waiting"
            and s["player2"] == ""
            and s["player1"] != username
            and s["player1"] != ""
        ):
            s["player2"] = username
            s["status"] = "active"

            if s["id"] not in game_states:
                # Try to load game state from XML; if not found, create new
                gs = load_game_state_from_xml(s["id"]) or create_initial_game_state()
                game_states[s["id"]] = gs

            save_session(s)
            return s, "joined"

    # Otherwise create a new session with this user as player1
    session_id = str(uuid.uuid4())[:8]
    now_str = datetime.now(timezone.utc).isoformat()

    new_sess = {
        "id": session_id,
        "status": "waiting",
        "player1": username,
        "player2": "",
        "currentColor": "white",
        "createdAt": now_str,
    }

    game_states[session_id] = create_initial_game_state()
    save_session(new_sess)
    return new_sess, "created"


# -----------------------------------------------------------------------------
# Game Logic Helpers (Tawla 31 rules)
# -----------------------------------------------------------------------------

def roll_die():
    return random.randint(1, 6)


def get_player_color_from_username(session_id, username):
    meta = load_session_meta(session_id)
    if not meta:
        return None
    if meta["player1"] == username:
        return "white"
    if meta["player2"] == username:
        return "black"
    return None


def is_in_enemy_zone(gs, color, point_idx):
    """
    Check if a checker is in the enemy zone (home board area for first-checker rule).
    White enemy zone: P0–P5
    Black enemy zone: P18–P23
    """
    if color == "black":
        sequence = get_black_sequence()
        enemy_zone_start_pos = sequence.index(18)  # P18–P23
    else:
        sequence = get_white_sequence()
        enemy_zone_start_pos = sequence.index(0)   # P0–P5 (correct)

    point_pos = sequence.index(point_idx)
    return point_pos >= enemy_zone_start_pos


def is_highest_checker(gs, color, point_idx):
    """Check if this is the highest (farthest advanced) checker in enemy zone."""
    if color == "black":
        sequence = get_black_sequence()
        current_pos = sequence.index(point_idx)
        for i in range(24):
            if gs["board"][i]["black"] > 0:
                pos = sequence.index(i)
                if pos < current_pos:
                    return False
        return True
    else:
        sequence = get_white_sequence()
        current_pos = sequence.index(point_idx)
        for i in range(24):
            if gs["board"][i]["white"] > 0:
                pos = sequence.index(i)
                if pos < current_pos:
                    return False
        return True


def all_checkers_in_enemy_zone(gs, color):
    """Check if all checkers are in the enemy zone (for bearing off phase)."""
    for i in range(24):
        if gs["board"][i][color] > 0:
            if not is_in_enemy_zone(gs, color, i):
                return False
    return True
def is_valid_simplified_move(gs, color, from_idx, to_idx):
    """
    Check if a move is valid based on current dice and Tawla 31 rules.
    Uses the same logic as calculate_simplified_moves so they stay consistent.
    Bearing off is ONLY allowed when phase == 'bearing-off'
    (which means all checkers are in enemy zone).
    """
    if color == "black":
        sequence = get_black_sequence()
    else:
        sequence = get_white_sequence()

    # ---------- Bearing off ----------
    if to_idx == "bear_off":
        # NEW RULE: only allowed in bearing-off phase (all checkers in enemy zone)
        if gs["phase"] != "bearing-off":
            return False

        from_pos = sequence.index(from_idx)
        distance_to_end = len(sequence) - from_pos

        for distance in gs["dice"]["remainingMoves"]:
            if distance >= distance_to_end:
                # exact distance or overshoot with highest checker
                if distance == distance_to_end or is_highest_checker(gs, color, from_idx):
                    return True
        return False

    # ---------- Normal move ----------
    try:
        from_pos = sequence.index(from_idx)
        to_pos = sequence.index(to_idx)
        distance = to_pos - from_pos
    except ValueError:
        return False

    # Must move forward
    if distance <= 0:
        return False

    # Must use one available dice distance
    if distance not in gs["dice"]["remainingMoves"]:
        return False

    enemy = "black" if color == "white" else "white"

    # Destination cannot be occupied by enemy (no hitting)
    if gs["board"][to_idx][enemy] > 0:
        return False

    # FIRST CHECKER RULE
    if not gs["firstCheckerMoved"][color]:
        first_pos = gs["firstCheckerPosition"][color]
        if 0 <= first_pos < 24 and gs["board"][first_pos][color] > 0:
            if from_idx != first_pos:
                return False
        # if bookkeeping is broken, we are lenient and allow

    return True

def execute_simplified_move(gs, from_idx, to_idx, color):
    """
    Execute a simplified move using dice values, including bearing off and doubles.
    Updates:
      - board
      - checkersLeft / checkersBorneOff
      - firstCheckerMoved / firstCheckerPosition
      - dice.remainingMoves
      - phase (bearing-off)
      - winner / matchFinished
      - turn switching
    """
    enemy = "black" if color == "white" else "white"
    board = gs["board"]

    # Choose movement sequence
    if color == "black":
        sequence = get_black_sequence()
    else:
        sequence = get_white_sequence()

    # ----------------- BEARING OFF -----------------
    if to_idx == "bear_off":
        # Distance from from_idx to end of path
        from_pos = sequence.index(from_idx)
        distance_to_end = len(sequence) - from_pos

        # Find a usable dice value
        valid_distance = None
        for distance in gs["dice"]["remainingMoves"]:
            if distance >= distance_to_end:
                if distance == distance_to_end or is_highest_checker(gs, color, from_idx):
                    valid_distance = distance
                    break

        if valid_distance is None:
            return False

        # Bear off the checker
        board[from_idx][color] -= 1
        gs["checkersLeft"][color] -= 1
        gs["checkersBorneOff"][color] += 1

        # Consume dice move
        gs["dice"]["remainingMoves"].remove(valid_distance)

        flash(
            f"🎯 {color.upper()} checker borne off from point {from_idx}! "
            f"{gs['checkersLeft'][color]} checkers remaining.",
            "success",
        )

    # ----------------- NORMAL MOVE -----------------
    else:
        try:
            from_pos = sequence.index(from_idx)
            to_pos = sequence.index(to_idx)
            distance = to_pos - from_pos
        except ValueError:
            return False

        # Must use an available dice distance
        if distance not in gs["dice"]["remainingMoves"]:
            return False

        # Destination blocked? (no hitting in this variant)
        if board[to_idx][enemy] > 0:
            return False

        # Move exactly one checker
        board[from_idx][color] -= 1
        board[to_idx][color] += 1

        # Track first checker path
        if not gs["firstCheckerMoved"][color]:
            start_point = 5 if color == "black" else 23
            if from_idx == start_point or from_idx == gs["firstCheckerPosition"][color]:
                gs["firstCheckerPosition"][color] = to_idx

        # Consume dice move
        gs["dice"]["remainingMoves"].remove(distance)

        flash(
            f"Moved {color} checker from point {from_idx} to point {to_idx}",
            "success",
        )

    # ----------------- FIRST CHECKER RULE -----------------
    if not gs["firstCheckerMoved"][color]:
        current_pos = gs["firstCheckerPosition"][color]
        current_pos_in_sequence = sequence.index(current_pos)

        if color == "black":
            # Black must reach enemy zone P18–P23
            if current_pos_in_sequence >= sequence.index(18):
                gs["firstCheckerMoved"][color] = True
                flash(
                    "🎉 First checker reached enemy zone! You can now move other checkers.",
                    "success",
                )
        else:
            # White must reach enemy zone P0–P5  (THIS IS THE IMPORTANT FIX)
            if current_pos_in_sequence >= sequence.index(0):
                gs["firstCheckerMoved"][color] = True
                flash(
                    "🎉 First checker reached enemy zone! You can now move other checkers.",
                    "success",
                )

    # ----------------- PHASE / WINNER CHECKS -----------------
    # Switch to bearing-off phase if all checkers are in enemy zone
    if all_checkers_in_enemy_zone(gs, color) and gs["phase"] == "normal":
        gs["phase"] = "bearing-off"
        flash(
            f"🎯 All {color.upper()} checkers in enemy zone! You can start bearing off.",
            "success",
        )

    # Check if this player has borne off all checkers
    if gs["checkersLeft"][color] == 0:
        handle_winner(gs, color)

    # ----------------- TURN / DICE MANAGEMENT -----------------
    is_doubles = (
        gs["dice"]["die1"]
        and gs["dice"]["die2"]
        and gs["dice"]["die1"] == gs["dice"]["die2"]
    )

    # If there are still moves left on the dice, see if any moves are actually possible
    if gs["dice"]["remainingMoves"] and not gs["matchFinished"]:
        possible_moves = calculate_simplified_moves(gs, color)
        if not possible_moves:  # No moves possible with remaining dice
            remaining_count = len(gs["dice"]["remainingMoves"])
            if is_doubles and remaining_count < 4:
                flash(
                    f"❌ No moves possible with remaining {remaining_count} moves. Turn ends.",
                    "info",
                )
            else:
                flash("❌ No moves possible with remaining dice. Turn ends.", "info")

            gs["turn"] = enemy
            gs["dice"]["die1"] = None
            gs["dice"]["die2"] = None
            gs["dice"]["remainingMoves"] = []

    # If *no* moves left at all and match not finished, switch turn
    if not gs["dice"]["remainingMoves"] and not gs["matchFinished"]:
        if is_doubles:
            flash("🎯 All four moves completed! Turn switches to opponent.", "info")
        else:
            flash("All moves completed! Turn switches to opponent.", "info")

        gs["turn"] = enemy
        gs["dice"]["die1"] = None
        gs["dice"]["die2"] = None
        gs["dice"]["remainingMoves"] = []

    return True


def handle_winner(gs, color):
    """
    Handle winner scoring for Tawla 31:
    - Score = opponent's remaining checkers on the board.
    - Add to match total. First to 31 wins the match.
    - If match not finished, reset board for next game but keep match score.
    """
    winner = color
    loser = "black" if color == "white" else "white"

    loser_checkers_left = gs["checkersLeft"][loser]
    score = loser_checkers_left

    gs["winner"] = winner
    gs["scores"][winner] = score
    gs["phase"] = "finished"

    gs["gameScore"][winner] += score

    flash(
        f"🏆 {winner.upper()} WINS THIS GAME! Scored {score} points. "
        f"Match score: {gs['gameScore']['white']} - {gs['gameScore']['black']}",
        "success",
    )

    if gs["gameScore"][winner] >= 31:
        gs["matchFinished"] = True
        flash(
            f"🎉🎉🎉 {winner.upper()} WINS THE MATCH "
            f"{gs['gameScore']['white']} - {gs['gameScore']['black']}! 🎉🎉🎉",
            "success",
        )
    else:
        reset_board_for_new_game(gs)


def reset_board_for_new_game(gs):
    """
    Reset the board for a new game (same match).
    Keeps match-level scores, resets per-game fields.
    """
    match_score_white = gs["gameScore"]["white"]
    match_score_black = gs["gameScore"]["black"]

    new_gs = create_initial_game_state()
    new_gs["gameScore"]["white"] = match_score_white
    new_gs["gameScore"]["black"] = match_score_black

    # Preserve that it's still the same match (not finished)
    new_gs["matchFinished"] = False

    gs.clear()
    gs.update(new_gs)
def calculate_simplified_moves(gs, color):
    """
    Calculate possible moves using dice.remainingMoves, including bearing off.
    Returns a dict: { from_idx: [to_idx1, to_idx2, ...] }
    - to_idx can be an int (board point index) or the string "bear_off".
    - Bearing off is ONLY allowed when all checkers are in enemy zone
      and gs["phase"] == "bearing-off".
    """
    # Must be this color's turn and in a movable phase
    if not gs or gs["turn"] != color or gs["phase"] not in ["normal", "bearing-off"]:
        return {}

    # If no dice rolled yet, no moves possible
    if not gs["dice"]["die1"] or not gs["dice"]["die2"]:
        return {}

    board = gs["board"]
    enemy = "black" if color == "white" else "white"

    if color == "black":
        sequence = get_black_sequence()
    else:
        sequence = get_white_sequence()

    available_distances = gs["dice"]["remainingMoves"]
    possible_moves = {}

    # ---------- FIRST CHECKER RULE (robust) ----------
    if not gs["firstCheckerMoved"][color]:
        first_pos = gs["firstCheckerPosition"][color]
        if 0 <= first_pos < 24 and board[first_pos][color] > 0:
            allowed_from_points = [first_pos]
        else:
            # Fallback: if bookkeeping is inconsistent, allow any checker
            allowed_from_points = [i for i in range(24) if board[i][color] > 0]
    else:
        # After first checker reached enemy zone, any checker can move
        allowed_from_points = [i for i in range(24) if board[i][color] > 0]

    # ---------- Build moves ----------
    for from_idx in allowed_from_points:
        if board[from_idx][color] <= 0:
            continue

        try:
            from_pos = sequence.index(from_idx)
        except ValueError:
            continue  # point not on movement path

        destinations = []

        for distance in available_distances:
            target_pos = from_pos + distance

            # --- Normal move on the board ---
            if target_pos < len(sequence):
                to_idx = sequence[target_pos]
                # No hitting: any enemy checker blocks this point
                if board[to_idx][enemy] == 0:
                    destinations.append(to_idx)

            # --- Bearing off: ONLY if phase == 'bearing-off' ---
            # That phase is set only when all_checkers_in_enemy_zone(gs, color) == True.
            if gs["phase"] == "bearing-off":
                if target_pos == len(sequence):
                    # Exact distance to bear off
                    destinations.append("bear_off")
                elif target_pos > len(sequence) and is_highest_checker(gs, color, from_idx):
                    # Overshoot allowed only if this checker is the highest one
                    destinations.append("bear_off")

        if destinations:
            # Remove duplicates while preserving order
            unique_destinations = []
            seen = set()
            for d in destinations:
                if d not in seen:
                    seen.add(d)
                    unique_destinations.append(d)

            possible_moves[from_idx] = unique_destinations

    # Debug – optional
    print(
        f"DEBUG calculate_simplified_moves: color={color}, "
        f"dice={gs['dice']['die1']},{gs['dice']['die2']} "
        f"remaining={gs['dice']['remainingMoves']} "
        f"result={possible_moves}"
    )

    return possible_moves



# -----------------------------------------------------------------------------
# Auth + Lobby Routes
# -----------------------------------------------------------------------------

@app.route("/")
def index():
    username = session.get("username")
    sessions = load_sessions()
    return render_template("index.html", username=username, sessions=sessions)


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""

        if not username or not password:
            flash("Username and password are required.", "error")
            return redirect(url_for("register"))

        if find_user(username):
            flash("Username already exists. Please choose another.", "error")
            return redirect(url_for("register"))

        password_hash = generate_password_hash(password)
        save_user(username, password_hash)
        flash("Registration successful. You can now log in.", "success")
        return redirect(url_for("login"))

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""

        user = find_user(username)
        if not user or not check_password_hash(user["password_hash"], password):
            flash("Invalid username or password.", "error")
            return redirect(url_for("login"))

        session["username"] = username
        flash(f"Welcome, {username}!", "success")
        return redirect(url_for("index"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("username", None)
    flash("You have been logged out.", "info")
    return redirect(url_for("index"))


@app.route("/quickplay")
def quickplay():
    if "username" not in session:
        flash("Please log in to play.", "error")
        return redirect(url_for("login"))

    username = session["username"]
    game_session, mode = find_or_create_session_for_user(username)

    if mode == "created":
        flash("Waiting for another player to join...", "info")
    else:
        flash("You joined the game as Player 2!", "success")

    return redirect(url_for("game_session", session_id=game_session["id"]))


@app.route("/join_session", methods=["POST"])
def join_session():
    """Join an existing waiting session as player2."""
    if "username" not in session:
        flash("Please log in to play.", "error")
        return redirect(url_for("login"))

    username = session["username"]
    session_id = request.form.get("session_id")

    if not session_id:
        flash("Invalid session.", "error")
        return redirect(url_for("index"))

    target_session = None
    sessions = load_sessions()
    for s in sessions:
        if (
            s["id"] == session_id
            and s["status"] == "waiting"
            and s["player2"] == ""
            and s["player1"] != username
        ):
            target_session = s
            break

    if not target_session:
        flash("Cannot join this session.", "error")
        return redirect(url_for("index"))

    target_session["player2"] = username
    target_session["status"] = "active"

    if target_session["id"] not in game_states:
        gs = load_game_state_from_xml(target_session["id"]) or create_initial_game_state()
        game_states[target_session["id"]] = gs

    save_session(target_session)

    flash("You joined the game as Player 2!", "success")
    return redirect(url_for("game_session", session_id=session_id))


# -----------------------------------------------------------------------------
# Game Route
# -----------------------------------------------------------------------------
@app.route("/game/<session_id>", methods=["GET", "POST"])
def game_session(session_id):
    if "username" not in session:
        flash("Please log in to play.", "error")
        return redirect(url_for("login"))

    username = session["username"]
    sess_meta = load_session_meta(session_id)

    if not sess_meta:
        flash("Game session not found.", "error")
        return redirect(url_for("index"))

    player1 = sess_meta["player1"]
    player2 = sess_meta["player2"]

    # Determine role / color
    if username == player1:
        user_color = "white"
        opponent = player2 or "(waiting for player 2...)"
        role = "player1"
    elif username == player2:
        user_color = "black"
        opponent = player1 or "(waiting for player 1...)"
        role = "player2"
    else:
        user_color = "spectator"
        opponent = f"{player1 or '(none)'} vs {player2 or '(none)'}"
        role = "spectator"

    # Ensure game state exists in memory (try to load from XML first)
    if session_id not in game_states:
        gs_from_xml = load_game_state_from_xml(session_id)
        if gs_from_xml is not None:
            game_states[session_id] = gs_from_xml
        else:
            game_states[session_id] = create_initial_game_state()
            save_session(sess_meta)

    gs = game_states[session_id]

    # ---------------------- POST: handle actions ----------------------
    if request.method == "POST":
        from_index = request.form.get("from_index")
        to_index = request.form.get("to_index")
        roll_dice = request.form.get("roll_dice")
        cancel_move = request.form.get("cancel_move")

        color = get_player_color_from_username(session_id, username)
        enemy = "black" if color == "white" else "white"

        if cancel_move:
            # Just clear selection
            return redirect(url_for("game_session", session_id=session_id))

        elif roll_dice and color:
            # Opening roll (one die each, to choose starter)
            if gs["phase"] == "opening-roll":
                r = roll_die()
                if color == "white":
                    gs["dice"]["starterRollWhite"] = r
                    flash(f"White rolls {r}", "info")
                else:
                    gs["dice"]["starterRollBlack"] = r
                    flash(f"Black rolls {r}", "info")

                w = gs["dice"]["starterRollWhite"]
                b = gs["dice"]["starterRollBlack"]
                if w and b:
                    if w > b:
                        gs["turn"] = "white"
                        gs["phase"] = "normal"
                        d1 = roll_die()
                        d2 = roll_die()
                        gs["dice"]["die1"] = d1
                        gs["dice"]["die2"] = d2

                        if d1 == d2:
                            gs["dice"]["remainingMoves"] = [d1, d1, d1, d1]
                            flash(f"🎲 DOUBLES! White rolled {d1}-{d2}. Four moves of {d1}.", "success")
                        else:
                            gs["dice"]["remainingMoves"] = [d1, d2]
                            flash(f"White starts! Rolled {d1} and {d2}.", "success")

                        if not calculate_simplified_moves(gs, "white"):
                            flash(
                                f"❌ White rolled {d1} and {d2}, but no moves possible. Turn to Black.",
                                "warning",
                            )
                            gs["turn"] = "black"
                            gs["dice"]["die1"] = None
                            gs["dice"]["die2"] = None
                            gs["dice"]["remainingMoves"] = []

                    elif b > w:
                        gs["turn"] = "black"
                        gs["phase"] = "normal"
                        d1 = roll_die()
                        d2 = roll_die()
                        gs["dice"]["die1"] = d1
                        gs["dice"]["die2"] = d2

                        if d1 == d2:
                            gs["dice"]["remainingMoves"] = [d1, d1, d1, d1]
                            flash(f"🎲 DOUBLES! Black rolled {d1}-{d2}. Four moves of {d1}.", "success")
                        else:
                            gs["dice"]["remainingMoves"] = [d1, d2]
                            flash(f"Black starts! Rolled {d1} and {d2}.", "success")

                        if not calculate_simplified_moves(gs, "black"):
                            flash(
                                f"❌ Black rolled {d1} and {d2}, but no moves possible. Turn to White.",
                                "warning",
                            )
                            gs["turn"] = "white"
                            gs["dice"]["die1"] = None
                            gs["dice"]["die2"] = None
                            gs["dice"]["remainingMoves"] = []

                    else:
                        # Tie -> re-roll
                        gs["dice"]["starterRollWhite"] = None
                        gs["dice"]["starterRollBlack"] = None
                        flash("Tie on opening roll. Both players roll again.", "info")

            # Main game phase roll
            elif gs["phase"] in ["normal", "bearing-off"] and gs["turn"] == color:
                d1 = roll_die()
                d2 = roll_die()
                gs["dice"]["die1"] = d1
                gs["dice"]["die2"] = d2

                if d1 == d2:
                    gs["dice"]["remainingMoves"] = [d1, d1, d1, d1]
                    flash(f"🎲 DOUBLES! Rolled {d1}-{d2}. Four moves of {d1}.", "success")
                else:
                    gs["dice"]["remainingMoves"] = [d1, d2]
                    flash(f"Rolled {d1} and {d2}.", "success")

                if not calculate_simplified_moves(gs, color):
                    flash(
                        f"❌ Rolled {d1} and {d2}, but no moves possible. Turn passes.",
                        "warning",
                    )
                    gs["turn"] = enemy
                    gs["dice"]["die1"] = None
                    gs["dice"]["die2"] = None
                    gs["dice"]["remainingMoves"] = []

        elif from_index and to_index and color:
            # Attempt to move a checker
            try:
                from_idx = int(from_index)
            except ValueError:
                flash("Invalid source point.", "error")
                return redirect(url_for("game_session", session_id=session_id))

            if to_index == "bear_off":
                to_idx = "bear_off"
            else:
                try:
                    to_idx = int(to_index)
                except ValueError:
                    flash("Invalid destination point.", "error")
                    return redirect(url_for("game_session", session_id=session_id))

            if (
                gs["turn"] == color
                and gs["phase"] in ["normal", "bearing-off"]
                and gs["board"][from_idx][color] > 0
            ):
                if is_valid_simplified_move(gs, color, from_idx, to_idx):
                    success = execute_simplified_move(gs, from_idx, to_idx, color)
                    if not success:
                        flash("Move failed unexpectedly.", "error")
                else:
                    enemy_checkers = 0
                    if isinstance(to_idx, int) and 0 <= to_idx < 24:
                        enemy_checkers = gs["board"][to_idx]["black" if color == "white" else "white"]

                    if enemy_checkers > 0 and to_idx != "bear_off":
                        flash(
                            f"❌ Cannot move to point {to_idx} - it is blocked by enemy checkers.",
                            "error",
                        )
                    elif to_idx == "bear_off":
                        flash(
                            f"❌ Cannot bear off from point {from_idx} with current dice.",
                            "error",
                        )
                    else:
                        flash("Invalid move according to Tawla 31 rules.", "error")

        elif from_index and not to_index and color:
            # Selecting a source point; redirect with from_index param
            return redirect(
                url_for("game_session", session_id=session_id, from_index=from_index)
            )

        # Persist state to XML
        meta = load_session_meta(session_id)
        if meta:
            save_session(meta)

        return redirect(url_for("game_session", session_id=session_id))

    # ---------------------- GET: render game state ----------------------
    from_index = request.args.get("from_index")

    possible_sources = []
    possible_destinations = []
    selected_from_index = None

    # We only calculate moves for the player whose turn it is
    if (
        user_color in ["white", "black"]
        and gs["turn"] == user_color
        and gs["phase"] in ["normal", "bearing-off"]
    ):
        possible_moves = calculate_simplified_moves(gs, user_color)
        possible_sources = list(possible_moves.keys())

        # IMPORTANT FIX:
        # Only allow selecting a point as source if it is in possible_sources.
        if from_index is not None:
            try:
                fi = int(from_index)
            except ValueError:
                fi = None

            if fi is not None and fi in possible_sources:
                selected_from_index = fi
                possible_destinations = possible_moves.get(fi, [])
            else:
                # Clicked on a point that has no legal moves -> ignore the selection
                selected_from_index = None
                possible_destinations = []

    return render_template(
        "game_nojs.html",
        username=username,
        session_id=session_id,
        user_color=user_color,
        opponent=opponent,
        session_status=sess_meta["status"],
        role=role,
        session=sess_meta,
        game_state=gs,
        possible_sources=possible_sources,
        possible_destinations=possible_destinations,
        selected_from_index=selected_from_index,
    )


# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------

if __name__ == "__main__":
    ensure_users_xml()
    ensure_sessions_xml()
    app.run(debug=True, host="0.0.0.0", port=2040)
