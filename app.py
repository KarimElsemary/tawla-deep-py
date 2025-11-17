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

# in-memory live game state: { session_id: game_state_dict }
game_states = {}


# ---------- XML helpers ----------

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
    """Force reload sessions from XML file to get latest changes"""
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

def create_initial_game_state():
    """
    Tawla 31 initial setup:
    - 15 black checkers in group0 → child6 (point 5)
    - 15 white checkers in group3 → child6 (point 23)
    """
    board = [{"white": 0, "black": 0} for _ in range(24)]
    
    # Black starts in group0 → child6 (point 5)
    board[5]["black"] = 15
    
    # White starts in group3 → child6 (point 23)  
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
        "scores": {"white": 0, "black": 0},
        "checkersLeft": {"white": 15, "black": 15},
        "checkersBorneOff": {"white": 0, "black": 0},  # NEW: Track borne off checkers
        "firstCheckerMoved": {"white": False, "black": False},
        "firstCheckerPosition": {"white": 23, "black": 5},
        "winner": None,
        "gameScore": {"white": 0, "black": 0},  # Total match score (first to 31 wins)
        "matchFinished": False,  # NEW: Track if match is complete
    }

def attach_gamestate_to_xml_session(s_el, game_state):
    """
    Writes a <gameState> element under <session>.
    """
    # remove old <gameState> if exists
    old = s_el.find("gameState")
    if old is not None:
        s_el.remove(old)

    gs_el = ET.SubElement(s_el, "gameState")
    ET.SubElement(gs_el, "turn").text = (game_state["turn"] or "")
    ET.SubElement(gs_el, "phase").text = game_state["phase"]

    dice = game_state["dice"]
    dice_el = ET.SubElement(gs_el, "dice")
    ET.SubElement(dice_el, "starterRollWhite").text = str(dice["starterRollWhite"] or "")
    ET.SubElement(dice_el, "starterRollBlack").text = str(dice["starterRollBlack"] or "")
    ET.SubElement(dice_el, "die1").text = str(dice["die1"] or "")
    ET.SubElement(dice_el, "die2").text = str(dice["die2"] or "")
    ET.SubElement(dice_el, "remainingMoves").text = ",".join(str(x) for x in dice["remainingMoves"])

    board_el = ET.SubElement(gs_el, "board")
    for idx, pt in enumerate(game_state["board"]):
        ET.SubElement(
            board_el,
            "point",
            index=str(idx),
            white=str(pt["white"]),
            black=str(pt["black"]),
        )

    scores_el = ET.SubElement(gs_el, "scores")
    ET.SubElement(scores_el, "white").text = str(game_state["scores"]["white"])
    ET.SubElement(scores_el, "black").text = str(game_state["scores"]["black"])

    cl_el = ET.SubElement(gs_el, "checkersLeft")
    ET.SubElement(cl_el, "white").text = str(game_state["checkersLeft"]["white"])
    ET.SubElement(cl_el, "black").text = str(game_state["checkersLeft"]["black"])
    
    fcm_el = ET.SubElement(gs_el, "firstCheckerMoved")
    ET.SubElement(fcm_el, "white").text = str(game_state.get("firstCheckerMoved", {}).get("white", False))
    ET.SubElement(fcm_el, "black").text = str(game_state.get("firstCheckerMoved", {}).get("black", False))
    
    # Add firstCheckerPosition to XML
    fcp_el = ET.SubElement(gs_el, "firstCheckerPosition")
    ET.SubElement(fcp_el, "white").text = str(game_state.get("firstCheckerPosition", {}).get("white", 23))
    ET.SubElement(fcp_el, "black").text = str(game_state.get("firstCheckerPosition", {}).get("black", 5))
    
    gs_el = ET.SubElement(gs_el, "gameScore")
    ET.SubElement(gs_el, "white").text = str(game_state.get("gameScore", {}).get("white", 0))
    ET.SubElement(gs_el, "black").text = str(game_state.get("gameScore", {}).get("black", 0))

    ET.SubElement(gs_el, "winner").text = game_state["winner"] or ""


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
    Fixed matchmaking for Quick Play:
    - Find a waiting session where player2 is empty and player1 != username
    - Join as player2
    - Otherwise create a new waiting session with user as player1
    """
    sessions = load_sessions()
    
    # First, try to find a waiting session to join
    for s in sessions:
        if (s["status"] == "waiting" and 
            s["player2"] == "" and 
            s["player1"] != username and 
            s["player1"] != ""):
            
            # Join as player2
            s["player2"] = username
            s["status"] = "active"
            
            # ensure game_state exists
            if s["id"] not in game_states:
                game_states[s["id"]] = create_initial_game_state()
            
            # Save the updated session to XML
            save_session(s)
            return s, "joined"

    # If no session to join, create a new one as player1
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


# ---------- Game Logic Helpers ----------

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


def get_black_sequence():
    """Define black's movement sequence"""
    return [
        5, 4, 3, 2, 1, 0,    # p5->p0
        11, 10, 9, 8, 7, 6,   # p11->p6  
        12, 13, 14, 15, 16, 17, # p12->p17
        18, 19, 20, 21, 22, 23  # p18->p23
    ]


def get_white_sequence():
    """Define white's movement sequence"""
    return [
        23, 22, 21, 20, 19, 18,  # p23->p18
        17, 16, 15, 14, 13, 12,   # p17->p12
        6, 7, 8, 9, 10, 11,       # p11->p6
        0, 1, 2, 3, 4, 5          # p5->p0
    ]
def is_valid_simplified_move(gs, color, from_idx, to_idx):
    """Check if the simplified move is valid using dice values, including bearing off"""
    if color == "black":
        sequence = get_black_sequence()
    else:
        sequence = get_white_sequence()
    
    # Handle bearing off
    if to_idx == "bear_off":
        if not (gs["phase"] == "bearing-off" or is_in_enemy_zone(gs, color, from_idx)):
            return False
        
        from_pos = sequence.index(from_idx)
        distance_to_end = len(sequence) - from_pos
        
        # Check if valid dice move exists for bearing off
        for distance in gs["dice"]["remainingMoves"]:
            if distance >= distance_to_end:
                if distance == distance_to_end or is_highest_checker(gs, color, from_idx):
                    return True
        return False
    
    # Normal move
    try:
        from_pos = sequence.index(from_idx)
        to_pos = sequence.index(to_idx)
        distance = to_pos - from_pos
    except ValueError:
        return False
    
    # Must move forward in sequence
    if distance <= 0:
        return False
    
    # Check if this distance is in remaining dice moves
    if distance not in gs["dice"]["remainingMoves"]:
        return False
    
    # Check if destination is not blocked by enemy checkers
    enemy = "black" if color == "white" else "white"
    if gs["board"][to_idx][enemy] > 0:
        return False
    
    # FIRST CHECKER RULE: Only allow moving the first checker until it reaches enemy zone
    if not gs["firstCheckerMoved"][color]:
        first_checker_pos = gs["firstCheckerPosition"][color]
        if from_idx != first_checker_pos:
            return False
    
    return True
def execute_simplified_move(gs, from_idx, to_idx, color):
    """Execute a simplified move using dice values, including bearing off and doubles"""
    enemy = "black" if color == "white" else "white"
    board = gs["board"]
    
    if color == "black":
        sequence = get_black_sequence()
        bearing_off_point = 23
    else:
        sequence = get_white_sequence()
        bearing_off_point = 5
    
    # Handle bearing off
    if to_idx == "bear_off":
        # Calculate the distance needed to bear off
        from_pos = sequence.index(from_idx)
        distance_to_end = len(sequence) - from_pos
        
        # Check if valid dice move exists for bearing off
        valid_distance = None
        for distance in gs["dice"]["remainingMoves"]:
            if distance >= distance_to_end:
                if distance == distance_to_end or is_highest_checker(gs, color, from_idx):
                    valid_distance = distance
                    break
        
        if not valid_distance:
            return False
        
        # Bear off the checker
        board[from_idx][color] -= 1
        gs["checkersLeft"][color] -= 1
        gs["checkersBorneOff"][color] += 1
        
        # Remove the used move from remaining moves
        gs["dice"]["remainingMoves"].remove(valid_distance)
        
        flash(f"🎯 Checker borne off from point {from_idx}! {gs['checkersLeft'][color]} checkers remaining.", "success")
        
    else:
        # Normal move
        try:
            from_pos = sequence.index(from_idx)
            to_pos = sequence.index(to_idx)
            distance = to_pos - from_pos
        except ValueError:
            return False
        
        # Check if this distance matches any of the remaining dice moves
        if distance not in gs["dice"]["remainingMoves"]:
            return False
        
        # Check if destination is blocked by enemy checkers
        if board[to_idx][enemy] > 0:
            return False
        
        # Move exactly 1 checker
        board[from_idx][color] -= 1
        board[to_idx][color] += 1
        
        # Track first checker position if this is the first checker being moved
        if not gs["firstCheckerMoved"][color]:
            start_point = 5 if color == "black" else 23
            if from_idx == start_point or from_idx == gs["firstCheckerPosition"][color]:
                gs["firstCheckerPosition"][color] = to_idx
        
        # Remove the used move from remaining moves
        gs["dice"]["remainingMoves"].remove(distance)
        
        flash(f"Moved checker from point {from_idx} to point {to_idx}", "success")
    
    # FIRST CHECKER RULE: Check if first checker has reached enemy zone
    if not gs["firstCheckerMoved"][color]:
        if color == "black":
            current_pos = gs["firstCheckerPosition"]["black"]
            current_pos_in_sequence = sequence.index(current_pos)
            if current_pos_in_sequence >= sequence.index(18):
                gs["firstCheckerMoved"][color] = True
                flash("🎉 First checker reached enemy zone! You can now move other checkers.", "success")
        else:
            current_pos = gs["firstCheckerPosition"]["white"]
            current_pos_in_sequence = sequence.index(current_pos)
            if current_pos_in_sequence >= sequence.index(5):
                gs["firstCheckerMoved"][color] = True
                flash("🎉 First checker reached enemy zone! You can now move other checkers.", "success")
    
    # Check if all checkers are in enemy zone (switch to bearing off phase)
    if all_checkers_in_enemy_zone(gs, color) and gs["phase"] == "normal":
        gs["phase"] = "bearing-off"
        flash(f"🎯 All checkers in enemy zone! {color.upper()} can now start bearing off.", "success")
    
    # Check for winner
    if gs["checkersLeft"][color] == 0:
        handle_winner(gs, color)
    
    # NEW: Special handling for doubles - check if all four moves are used
    is_doubles = gs["dice"]["die1"] == gs["dice"]["die2"] if gs["dice"]["die1"] and gs["dice"]["die2"] else False
    
    # Check if any moves are still possible after this move
    if gs["dice"]["remainingMoves"] and not gs["matchFinished"]:
        possible_moves = calculate_simplified_moves(gs, color)
        if not possible_moves:  # No moves possible with remaining dice
            if is_doubles and len(gs["dice"]["remainingMoves"]) < 4:
                flash(f"❌ No moves possible with remaining {len(gs['dice']['remainingMoves'])} moves. Turn ends.", "info")
            else:
                flash("❌ No moves possible with remaining dice. Turn ends.", "info")
            gs["turn"] = enemy
            gs["dice"]["die1"] = None
            gs["dice"]["die2"] = None
    
    # If no moves left, switch turn
    if not gs["dice"]["remainingMoves"] and not gs["matchFinished"]:
        gs["turn"] = enemy
        gs["dice"]["die1"] = None
        gs["dice"]["die2"] = None
    
    return True
def handle_winner(gs, color):
    """Handle game winner and scoring"""
    winner = color
    loser = "black" if color == "white" else "white"
    
    # Calculate score based on opponent's remaining checkers
    loser_checkers_left = gs["checkersLeft"][loser]
    score = loser_checkers_left
    
    # Update game scores
    gs["winner"] = winner
    gs["scores"][winner] = score
    gs["phase"] = "finished"
    
    # Update match score
    gs["gameScore"][winner] += score
    
    flash(f"🏆 {winner.upper()} WINS THE GAME! Scored {score} points. "
          f"Match score: {gs['gameScore']['white']}-{gs['gameScore']['black']}", "success")
    
    # Check if match is complete (first to 31 points)
    if gs["gameScore"][winner] >= 31:
        gs["matchFinished"] = True
        flash(f"🎉🎉🎉 {winner.upper()} WINS THE MATCH {gs['gameScore']['white']}-{gs['gameScore']['black']}! 🎉🎉🎉", "success")
    else:
        # Reset board for next game but keep match score
        reset_board_for_new_game(gs)

def reset_board_for_new_game(gs):
    """Reset the board for a new game while keeping match scores"""
    # Save match scores
    match_score_white = gs["gameScore"]["white"]
    match_score_black = gs["gameScore"]["black"]
    
    # Create new game state
    new_gs = create_initial_game_state()
    
    # Restore match scores
    new_gs["gameScore"]["white"] = match_score_white
    new_gs["gameScore"]["black"] = match_score_black
    
    # Update the game state
    gs.update(new_gs)

def check_if_any_moves_possible(gs, color):
    """Check if any moves are possible with the current dice"""
    if not gs["dice"]["die1"] or not gs["dice"]["die2"]:
        return True  # No dice rolled yet, so we don't know
    
    possible_moves = calculate_simplified_moves(gs, color)
    return len(possible_moves) > 0
def calculate_simplified_moves(gs, color):
    """Calculate possible moves using dice values and simplified movement, including bearing off"""
    if not gs or gs["turn"] != color or gs["phase"] not in ["normal", "bearing-off"]:
        return {}
    
    # If no dice rolled yet, no moves possible
    if not gs["dice"]["die1"] or not gs["dice"]["die2"]:
        return {}
    
    possible_moves = {}
    board = gs["board"]
    enemy = "black" if color == "white" else "white"
    
    if color == "black":
        sequence = get_black_sequence()
        enemy_zone_start = 18
        bearing_off_point = 23  # Black bears off from P23
    else:
        sequence = get_white_sequence()
        enemy_zone_start = 0
        bearing_off_point = 5   # White bears off from P5
    
    # Get available moves from dice
    available_distances = gs["dice"]["remainingMoves"]
    
    # FIRST CHECKER RULE: Only allow moving the first checker until it reaches enemy zone
    if not gs["firstCheckerMoved"][color]:
        # Only allow moves from the first checker's current position
        first_checker_pos = gs["firstCheckerPosition"][color]
        allowed_from_points = [first_checker_pos]
    else:
        # After first checker reaches enemy zone, all points with checkers are allowed
        allowed_from_points = [i for i in range(24) if board[i][color] > 0]
    
    # Calculate moves for each allowed point
    for from_idx in allowed_from_points:
        if board[from_idx][color] > 0:  # Has checkers
            try:
                from_pos = sequence.index(from_idx)
                destinations = []
                
                # Check each available dice distance
                for distance in available_distances:
                    target_pos = from_pos + distance
                    
                    # Check if target position is valid for normal movement
                    if target_pos < len(sequence):
                        to_idx = sequence[target_pos]
                        
                        # Check if destination is valid (not blocked by enemy checkers)
                        if board[to_idx][enemy] == 0:  # No enemy checkers allowed
                            destinations.append(to_idx)
                    
                    # BEARING OFF: Check if checker can be borne off
                    if gs["phase"] == "bearing-off" or is_in_enemy_zone(gs, color, from_idx):
                        # Check if exact bearing off is possible
                        if target_pos == len(sequence):  # Exact move to bear off
                            destinations.append("bear_off")  # Special destination for bearing off
                        elif target_pos > len(sequence):  # Can bear off with higher dice
                            # Only allow bearing off if no checkers behind this one
                            if is_highest_checker(gs, color, from_idx):
                                destinations.append("bear_off")
                
                # Remove duplicates and handle bearing off
                destinations = sorted(list(set(destinations)))
                
                if destinations:
                    possible_moves[from_idx] = destinations
                        
            except ValueError:
                continue
    
    return possible_moves
def is_in_enemy_zone(gs, color, point_idx):
    """Check if a checker is in the enemy zone (ready for bearing off)"""
    if color == "black":
        sequence = get_black_sequence()
        enemy_zone_start_pos = sequence.index(18)  # P18-P23 is enemy zone for black
        point_pos = sequence.index(point_idx)
        return point_pos >= enemy_zone_start_pos
    else:
        sequence = get_white_sequence()
        enemy_zone_start_pos = sequence.index(5)   # P0-P5 is enemy zone for white
        point_pos = sequence.index(point_idx)
        return point_pos >= enemy_zone_start_pos

def is_highest_checker(gs, color, point_idx):
    """Check if this is the highest (farthest advanced) checker"""
    if color == "black":
        sequence = get_black_sequence()
        current_pos = sequence.index(point_idx)
        # Check if any checker is behind this one
        for i in range(24):
            if gs["board"][i]["black"] > 0:
                pos = sequence.index(i)
                if pos < current_pos:  # Found a checker behind
                    return False
        return True
    else:
        sequence = get_white_sequence()
        current_pos = sequence.index(point_idx)
        # Check if any checker is behind this one
        for i in range(24):
            if gs["board"][i]["white"] > 0:
                pos = sequence.index(i)
                if pos < current_pos:  # Found a checker behind
                    return False
        return True

def all_checkers_in_enemy_zone(gs, color):
    """Check if all checkers are in the enemy zone (ready for bearing off)"""
    for i in range(24):
        if gs["board"][i][color] > 0:
            if not is_in_enemy_zone(gs, color, i):
                return False
    return True
# ---------- Auth + Lobby Routes ----------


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
    """Handle joining an existing session as player2"""
    if "username" not in session:
        flash("Please log in to play.", "error")
        return redirect(url_for("login"))

    username = session["username"]
    session_id = request.form.get("session_id")
    
    if not session_id:
        flash("Invalid session.", "error")
        return redirect(url_for("index"))

    # Load the session
    target_session = None
    sessions = load_sessions()
    for s in sessions:
        if s["id"] == session_id and s["status"] == "waiting" and s["player2"] == "" and s["player1"] != username:
            target_session = s
            break

    if not target_session:
        flash("Cannot join this session.", "error")
        return redirect(url_for("index"))

    # Join as player2
    target_session["player2"] = username
    target_session["status"] = "active"
    
    # Ensure game state exists
    if target_session["id"] not in game_states:
        game_states[target_session["id"]] = create_initial_game_state()
    
    # Save the updated session
    save_session(target_session)
    
    flash("You joined the game as Player 2!", "success")
    return redirect(url_for("game_session", session_id=session_id))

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

    # determine role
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

    # ensure game state exists
    if session_id not in game_states:
        game_states[session_id] = create_initial_game_state()
        save_session(sess_meta)

    gs = game_states[session_id]
    
    # Handle POST requests (game actions)
    if request.method == "POST":
        from_index = request.form.get("from_index")
        to_index = request.form.get("to_index")
        roll_dice = request.form.get("roll_dice")
        cancel_move = request.form.get("cancel_move")
        
        color = get_player_color_from_username(session_id, username)
        enemy = "black" if color == "white" else "white"
        
        if cancel_move:
            # Cancel move selection
            return redirect(url_for("game_session", session_id=session_id))
        
        elif roll_dice and color:
            # Handle dice rolling
            if gs["phase"] == "opening-roll":
                # Opening roll phase
                r = roll_die()
                if color == "white":
                    gs["dice"]["starterRollWhite"] = r
                else:
                    gs["dice"]["starterRollBlack"] = r
                
                # Check if both players have rolled
                w = gs["dice"]["starterRollWhite"]
                b = gs["dice"]["starterRollBlack"]
                if w and b:
                    if w > b:
                        gs["turn"] = "white"
                        gs["phase"] = "normal"
                        # White rolls two dice to start
                        d1 = roll_die()
                        d2 = roll_die()
                        gs["dice"]["die1"] = d1
                        gs["dice"]["die2"] = d2
                        
                        # Handle doubles (same number on both dice)
                        if d1 == d2:
                            gs["dice"]["remainingMoves"] = [d1, d1, d1, d1]  # Four moves of the same value
                            flash(f"🎲 DOUBLES! White rolled {d1} and {d2}. You get FOUR moves of {d1}!", "success")
                        else:
                            gs["dice"]["remainingMoves"] = [d1, d2]
                            flash(f"White starts! Rolled {d1} and {d2}. You can move {d1} and {d2} steps.", "success")
                        
                        # Check if any moves are possible with these dice
                        possible_moves = calculate_simplified_moves(gs, "white")
                        if not possible_moves:
                            flash(f"❌ White rolled {d1} and {d2}, but no moves are possible! Turn passes to Black.", "warning")
                            gs["turn"] = "black"
                            gs["dice"]["die1"] = None
                            gs["dice"]["die2"] = None
                            
                    elif b > w:
                        gs["turn"] = "black"
                        gs["phase"] = "normal"
                        # Black rolls two dice to start
                        d1 = roll_die()
                        d2 = roll_die()
                        gs["dice"]["die1"] = d1
                        gs["dice"]["die2"] = d2
                        
                        # Handle doubles (same number on both dice)
                        if d1 == d2:
                            gs["dice"]["remainingMoves"] = [d1, d1, d1, d1]  # Four moves of the same value
                            flash(f"🎲 DOUBLES! Black rolled {d1} and {d2}. You get FOUR moves of {d1}!", "success")
                        else:
                            gs["dice"]["remainingMoves"] = [d1, d2]
                            flash(f"Black starts! Rolled {d1} and {d2}. You can move {d1} and {d2} steps.", "success")
                        
                        # Check if any moves are possible with these dice
                        possible_moves = calculate_simplified_moves(gs, "black")
                        if not possible_moves:
                            flash(f"❌ Black rolled {d1} and {d2}, but no moves are possible! Turn passes to White.", "warning")
                            gs["turn"] = "white"
                            gs["dice"]["die1"] = None
                            gs["dice"]["die2"] = None
                            
                    else:
                        # tie -> re-roll
                        gs["dice"]["starterRollWhite"] = None
                        gs["dice"]["starterRollBlack"] = None
                        flash("Tie! Both players roll again.", "info")
                        
            elif gs["phase"] in ["normal", "bearing-off"] and gs["turn"] == color:
                # Main game phase - player rolls two dice
                d1 = roll_die()
                d2 = roll_die()
                gs["dice"]["die1"] = d1
                gs["dice"]["die2"] = d2
                
                # Handle doubles (same number on both dice)
                if d1 == d2:
                    gs["dice"]["remainingMoves"] = [d1, d1, d1, d1]  # Four moves of the same value
                    flash(f"🎲 DOUBLES! Rolled {d1} and {d2}. You get FOUR moves of {d1}!", "success")
                else:
                    gs["dice"]["remainingMoves"] = [d1, d2]
                    flash(f"Rolled {d1} and {d2}. You can move {d1} and {d2} steps.", "success")
                
                # Check if any moves are possible with these dice
                possible_moves = calculate_simplified_moves(gs, color)
                if not possible_moves:
                    flash(f"❌ Rolled {d1} and {d2}, but no moves are possible! Turn passes to opponent.", "warning")
                    gs["turn"] = enemy
                    gs["dice"]["die1"] = None
                    gs["dice"]["die2"] = None
        
        elif from_index and to_index and color:
            # Handle checker move with dice-based movement
            from_idx = int(from_index)
            to_idx = int(to_index)
            
            print(f"DEBUG: Attempting move from {from_idx} to {to_idx} for {color}")
            print(f"DEBUG: Remaining moves: {gs['dice']['remainingMoves']}")
            
            # Validate move
            if (gs["turn"] == color and 
                gs["phase"] in ["normal", "bearing-off"] and
                gs["board"][from_idx][color] > 0):
                
                if is_valid_simplified_move(gs, color, from_idx, to_idx):
                    print(f"DEBUG: Move is valid, executing...")
                    success = execute_simplified_move(gs, from_idx, to_idx, color)
                    if success:
                        # Check if turn is over (either no moves left or no possible moves)
                        if not gs["dice"]["remainingMoves"]:
                            is_doubles = gs["dice"]["die1"] == gs["dice"]["die2"] if gs["dice"]["die1"] and gs["dice"]["die2"] else False
                            if is_doubles:
                                flash("🎯 All four moves completed! Turn switches to opponent.", "info")
                            else:
                                flash("All moves completed! Turn switches to opponent.", "info")
                        else:
                            # Check if any moves are possible with remaining dice
                            possible_moves = calculate_simplified_moves(gs, color)
                            if not possible_moves:
                                is_doubles = gs["dice"]["die1"] == gs["dice"]["die2"] if gs["dice"]["die1"] and gs["dice"]["die2"] else False
                                remaining_count = len(gs["dice"]["remainingMoves"])
                                if is_doubles and remaining_count < 4:
                                    flash(f"❌ No moves possible with remaining {remaining_count} moves. Turn ends.", "info")
                                else:
                                    flash("❌ No moves possible with remaining dice. Turn ends.", "info")
                                gs["turn"] = enemy
                                gs["dice"]["die1"] = None
                                gs["dice"]["die2"] = None
                    else:
                        flash("Move failed!", "error")
                else:
                    print(f"DEBUG: Move is INVALID")
                    # Check why the move is invalid for better error messages
                    enemy_checkers = gs["board"][to_idx]["black" if color == "white" else "white"]
                    if enemy_checkers > 0:
                        flash(f"❌ Cannot move to point {to_idx} - it's occupied by enemy checkers!", "error")
                    elif to_idx == "bear_off":
                        flash(f"❌ Cannot bear off from point {from_idx} with current dice!", "error")
                    else:
                        # Check if it's a distance issue
                        if color == "black":
                            sequence = get_black_sequence()
                        else:
                            sequence = get_white_sequence()
                        try:
                            from_pos = sequence.index(from_idx)
                            to_pos = sequence.index(to_idx)
                            distance = to_pos - from_pos
                            if distance not in gs["dice"]["remainingMoves"]:
                                flash(f"❌ Invalid move distance! You need to move exactly {distance} steps, but available moves are: {gs['dice']['remainingMoves']}", "error")
                            else:
                                flash("Invalid move! Check if you're following the movement rules.", "error")
                        except ValueError:
                            flash("Invalid move! Check if you're following the movement rules.", "error")
        
        elif from_index and not to_index and color:
            # Just selecting a source point - redirect with from_index parameter
            return redirect(url_for("game_session", session_id=session_id, from_index=from_index))
        
        # Save state and redirect
        meta = load_session_meta(session_id)
        if meta:
            save_session(meta)
        return redirect(url_for("game_session", session_id=session_id))

    # GET request - render game state
    from_index = request.args.get("from_index")
    
    # Calculate highlighting information using simplified movement
    possible_sources = []
    possible_destinations = []
    selected_from_index = None
    
    if user_color in ["white", "black"] and gs["turn"] == user_color and gs["phase"] in ["normal", "bearing-off"]:
        possible_moves = calculate_simplified_moves(gs, user_color)
        possible_sources = list(possible_moves.keys())
        
        print(f"DEBUG: User color: {user_color}, Turn: {gs['turn']}")
        print(f"DEBUG: Phase: {gs['phase']}")
        if gs["dice"]["die1"] and gs["dice"]["die2"]:
            print(f"DEBUG: Dice - {gs['dice']['die1']} and {gs['dice']['die2']}")
            print(f"DEBUG: Remaining moves: {gs['dice']['remainingMoves']}")
        print(f"DEBUG: Possible sources: {possible_sources}")
        
        # If a source is selected, get possible destinations
        if from_index:
            selected_from_index = int(from_index)
            possible_destinations = possible_moves.get(selected_from_index, [])
            print(f"DEBUG: Selected {selected_from_index}, possible destinations: {possible_destinations}")
    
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
        selected_from_index=selected_from_index
    )

if __name__ == "__main__":
    ensure_users_xml()
    ensure_sessions_xml()
    app.run(debug=True, host='0.0.0.0', port=2040)