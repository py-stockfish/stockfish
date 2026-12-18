"""
This module implements the Stockfish class.

Copyright (c) 2016-2026 by Ilya Zhelyabuzhsky and contributors (https://github.com/py-stockfish/stockfish/graphs/contributors).
License: MIT. See LICENSE for more details.
"""

from __future__ import annotations

import copy
import datetime
import os
import platform
import re
import subprocess
import threading
import warnings
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum
from typing import Any, ClassVar

from .streaming import StreamState, stream_reader
from .types import (
    Func,
    MoveEvaluation,
    StockfishException,
    StockfishParameters,
    StockfishVersion,
)


class Stockfish:
    """Integrates the Stockfish chess engine (https://stockfishchess.org) with Python."""

    # Used in test_models: will count how many times the del function is called.
    _del_counter: int = 0

    # Set while a stream (see `start_streaming`) is running. A class attribute so it exists even
    # if `__init__` fails part way and `__del__` still runs.
    _stream_thread: threading.Thread | None = None

    _RELEASES: ClassVar[dict[str, str]] = {
        "18.0": "2026-01-31",
        "17.1": "2025-03-30",
        "17.0": "2024-09-06",
        "16.1": "2024-02-24",
        "16.0": "2023-06-30",
        "15.1": "2022-12-04",
        "15.0": "2022-04-18",
        "14.1": "2021-10-28",
        "14.0": "2021-07-02",
        "13.0": "2021-02-19",
        "12.0": "2020-09-02",
        "11.0": "2020-01-18",
        "10.0": "2018-11-29",
    }

    _PIECE_CHARS = ("P", "N", "B", "R", "Q", "K", "p", "n", "b", "r", "q", "k")

    # _PARAM_RESTRICTIONS stores the types of each of the params, and any applicable min and max values, based
    # off the Stockfish source code: https://github.com/official-stockfish/Stockfish/blob/65ece7d985291cc787d6c804a33f1dd82b75736d/src/ucioption.cpp#L58-L82
    _PARAM_RESTRICTIONS: ClassVar[dict[str, tuple[type, int | None, int | None]]] = {
        "Debug Log File": (str, None, None),
        "Threads": (int, 1, 1024),
        "Hash": (int, 1, 2 ** (25 if "64" in platform.machine() else 11)),
        "Ponder": (bool, None, None),
        "MultiPV": (int, 1, 500),
        "Skill Level": (int, 0, 20),
        "Move Overhead": (int, 0, 5000),
        "Slow Mover": (int, 10, 1000),
        "UCI_Chess960": (bool, None, None),
        "UCI_LimitStrength": (bool, None, None),
        "UCI_Elo": (int, 1320, 3190),
        "Contempt": (int, -100, 100),
        "Min Split Depth": (int, 0, 12),
        "Minimum Thinking Time": (int, 0, 5000),
        "UCI_ShowWDL": (bool, None, None),
    }
    """
        _PARAM_RESTRICTIONS stores the types of each of the params, and any applicable min and max values, based off the Stockfish
        source code: https://github.com/official-stockfish/Stockfish/blob/65ece7d985291cc787d6c804a33f1dd82b75736d/src/ucioption.cpp#L58-L82
    """

    _DEFAULT_STOCKFISH_PARAMS: StockfishParameters = StockfishParameters(
        debug_log_file="",
        contempt=0,
        min_split_depth=0,
        threads=1,
        ponder=False,
        hash=16,
        multipv=1,
        skill_level=20,
        move_overhead=10,
        minimum_thinking_time=20,
        slow_mover=100,
        uci_chess960=False,
        uci_limit_strength=False,
        uci_elo=1350,
    )

    def __init__(
        self,
        path: str = "stockfish",
        depth: int = 15,
        parameters: dict[str, str | int | bool] | None = None,
        num_nodes: int = 1000000,
        turn_perspective: bool = True,
        debug_view: bool = False,
    ) -> None:
        """Initializes the Stockfish engine.

        Example:

        >>> from stockfish import Stockfish
        >>> stockfish = Stockfish()
        """
        self._debug_view: bool = debug_view
        self._stream = StreamState()

        self._path: str = path
        self._stockfish = subprocess.Popen(
            self._path,
            universal_newlines=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

        self._has_quit_command_been_sent: bool = False

        self._set_stockfish_version()

        self._put("uci")

        self.set_depth(depth)
        self.set_num_nodes(num_nodes)
        self.set_turn_perspective(turn_perspective)

        self._raw_stockfish_output: dict[str, list[str]] = {}

        self._parameters: StockfishParameters = copy.deepcopy(
            Stockfish._DEFAULT_STOCKFISH_PARAMS
        )
        self.update_engine_parameters(Stockfish._DEFAULT_STOCKFISH_PARAMS.to_dict())
        self.update_engine_parameters(parameters)

        if self.does_current_engine_version_have_wdl_option():
            self._set_option("UCI_ShowWDL", True, False)

        self._is_ready()

    def set_debug_view(self, activate: bool) -> None:
        self._debug_view = activate

    def get_engine_parameters(self) -> dict[str, str | int | bool]:
        """Returns a deep copy of the dictionary storing the current engine
        parameters."""
        return self._parameters.to_dict()

    def get_parameters(self) -> None:
        """Returns the current engine parameters being used. *Discontinued, see `get_engine_parameters()` instead*."""

        raise NotImplementedError(
            """The values for 'Ponder', 'UCI_Chess960', and 'UCI_LimitStrength' have been updated from
               strings to bools in a new release of the python stockfish package. As a result, this
               'get_parameters()' function has been discontinued, in an effort to avoid existing users
               unknowingly getting bugs. It has been replaced with 'get_engine_parameters()'."""
        )

    def update_engine_parameters(
        self, parameters: dict[str, str | int | bool] | None
    ) -> None:
        """Updates the Stockfish engine parameters.

        `parameters`

        - Contains (key, value) pairs which will be used to update the Stockfish engine's current parameters.

        Example:

        >>> stockfish.update_engine_parameters({'Threads': 2})
        """
        if not parameters:
            return

        new_param_values = copy.deepcopy(parameters)
        current_params_as_dict = self._parameters.to_dict()

        for key in new_param_values:
            if key not in current_params_as_dict:
                raise ValueError(f"'{key}' is not a key that exists.")
            if key in (
                "Ponder",
                "UCI_Chess960",
                "UCI_LimitStrength",
            ) and not isinstance(new_param_values[key], bool):
                raise ValueError(
                    f"The value for the '{key}' key has been updated from a string to a bool in a new release of the python stockfish package."
                )
            self._validate_param_val(key, new_param_values[key])

        if ("Skill Level" in new_param_values) != (
            "UCI_Elo" in new_param_values
        ) and "UCI_LimitStrength" not in new_param_values:
            # This means the user wants to update the Skill Level or UCI_Elo (only one,
            # not both), and that they didn't specify a new value for UCI_LimitStrength.
            # So, update UCI_LimitStrength, in case it's not the right value currently.
            if "Skill Level" in new_param_values:
                new_param_values.update({"UCI_LimitStrength": False})
            elif "UCI_Elo" in new_param_values:
                new_param_values.update({"UCI_LimitStrength": True})

        if going_to_set_threads := ("Threads" in new_param_values):
            # Recommended to set the hash param after threads.
            threads_value = new_param_values["Threads"]
            del new_param_values["Threads"]
            hash_value = None
            if "Hash" in new_param_values:
                hash_value = new_param_values["Hash"]
                del new_param_values["Hash"]
            else:
                hash_value = self._parameters.hash
            new_param_values["Threads"] = threads_value
            new_param_values["Hash"] = hash_value

        for name, value in new_param_values.items():
            if name == "Hash" and going_to_set_threads:
                raise RuntimeError(
                    "Unexpected error - should be setting hash after threads"
                )
            if name == "Threads":
                going_to_set_threads = False
            self._set_option(name, value)
        self.set_fen_position(self.get_fen_position())
        # Getting SF to set the position again, since UCI option(s) have been updated.

    def reset_engine_parameters(self) -> None:
        """Resets the Stockfish engine parameters."""
        self.update_engine_parameters(Stockfish._DEFAULT_STOCKFISH_PARAMS.to_dict())

    def send_ucinewgame_command(self) -> None:
        """
        Sends the `ucinewgame` command to the Stockfish engine. This will clear Stockfish's
        hash table, which is relatively expensive and should generally only be done if the
        new position will be completely unrelated to the current one (such as a new game).
        """
        if self._stockfish.poll() is None:
            self._put("ucinewgame")
            self._is_ready()

    def _stockfish_exception_error_msg(self) -> str:
        if self._stockfish.poll() is None:
            raise RuntimeError(
                "This function shouldn't be called while the stockfish process is alive."
            )
        return (
            "You already quit the Stockfish process"
            if self._has_quit_command_been_sent
            else "The Stockfish process has crashed"
        )

    def _put(self, command: str) -> None:
        """Sends a command to the Stockfish engine. Note that this function shouldn't be called if
        there's any existing output in stdout that's still needed."""
        if self._stream_thread is not None:
            raise RuntimeError(
                "Stockfish is streaming; call stop_streaming() before using other functions."
            )
        if not self._stockfish.stdin:
            raise BrokenPipeError()
        if any(x in command for x in ("\n", "\r")):
            raise ValueError("You've sent multiple lines in as an argument!")
        if self._stockfish.poll() is not None:
            raise StockfishException(self._stockfish_exception_error_msg())
        if self._has_quit_command_been_sent:
            return
        if command != "isready":
            self._is_ready()
        if self._debug_view:
            print(f">>> {command}\n")
        self._stockfish.stdin.write(f"{command}\n")
        self._stockfish.stdin.flush()
        if command == "quit":
            self._has_quit_command_been_sent = True

    def _read_line(self) -> str:
        if not self._stockfish.stdout:
            raise BrokenPipeError()
        if self._stockfish.poll() is not None:
            raise StockfishException(self._stockfish_exception_error_msg())
        line = self._stockfish.stdout.readline().strip()
        if self._debug_view:
            print(line)
        return line

    def _discard_remaining_stdout_lines(self, substr_in_last_line: str) -> None:
        """Calls _read_line() until encountering `substr_in_last_line` in the line."""
        while substr_in_last_line not in self._read_line():
            pass

    def _set_option(
        self,
        name: str,
        value: str | int | bool,
        update_parameters_attribute: bool = True,
    ) -> None:
        self._validate_param_val(name, value)
        str_rep_value = str(value)
        if isinstance(value, bool):
            str_rep_value = str_rep_value.lower()
        self._put(f"setoption name {name} value {str_rep_value}")
        if update_parameters_attribute:
            self._parameters.update({name: value})
        self._is_ready()

    def _validate_param_val(self, name: str, value: Any) -> None:
        if name not in Stockfish._PARAM_RESTRICTIONS:
            raise ValueError(f"{name} is not a supported engine parameter")
        required_type, minimum, maximum = Stockfish._PARAM_RESTRICTIONS[name]
        if type(value) is not required_type:
            raise ValueError(f"{value} is not of type {required_type}")
        if minimum is not None and type(value) is int and value < minimum:
            raise ValueError(f"{value} is below {name}'s minimum value of {minimum}")
        if maximum is not None and type(value) is int and value > maximum:
            raise ValueError(f"{value} is over {name}'s maximum value of {maximum}")

    def _is_ready(self) -> None:
        """Waits if the engine is busy. Note that this function shouldn't be called if
        there's any existing output in stdout that's still needed."""
        self._put("isready")
        while self._read_line() != "readyok":
            pass

    def _go(self) -> None:
        self._put(f"go depth {self._depth}")

    def _go_nodes(self) -> None:
        self._put(f"go nodes {self._num_nodes}")

    def _go_time(self, time: int) -> None:
        self._put(f"go movetime {time}")

    def _go_remaining_time(self, wtime: int | None, btime: int | None) -> None:
        cmd = "go"
        if wtime is not None:
            cmd += f" wtime {wtime}"
        if btime is not None:
            cmd += f" btime {btime}"
        self._put(cmd)

    def _go_perft(self, depth: int) -> None:
        self._put(f"go perft {depth}")

    def _on_weaker_setting(self) -> bool:
        return self._parameters.uci_limit_strength or self._parameters.skill_level < 20

    def _weaker_setting_warning(self, message: str) -> None:
        """Will issue a warning, referring to the function that calls this one."""
        warnings.warn(message, stacklevel=3)

    def set_fen_position(self, fen_position: str, do_validation: bool = True) -> None:
        """Sets the current board position from Forsyth-Edwards notation (FEN).

        **Note to existing users**: the `send_ucinewgame_token: bool = True` param has been removed,
        and this function will no longer send the `ucinewgame` command to Stockfish.

        `fen_position`

        - FEN string of board position.

        `do_validation`

        - Whether to check if the fen syntax is (likely) valid first.

        Example:

        >>> stockfish.set_fen_position("1nb1k1n1/pppppppp/8/6r1/5bqK/6r1/8/8 w - - 2 2")
        """
        if do_validation and not Stockfish._is_fen_syntax_valid(fen_position):
            raise ValueError(
                """
                This fen appears to be invalid. If you're sure it's not, call this function with `do_validation = False`."""
            )
        self._put(f"position fen {' '.join(fen_position.split())}")

    def _make_moves_from_given_position(self, moves: list[str], fen: str) -> None:
        if any(x for x in moves if x != "".join(x.split())):
            raise ValueError(
                "Each move should be a string, and should not contain any whitespace"
            )
        old_fen = self.get_fen_position()
        self.set_fen_position(fen)
        if not moves:
            return
        expected_new_fullmove_count = (
            self._full_move_count() + self._expected_full_move_increase(len(moves))
        )
        should_be_whites_turn_after = self._will_be_whites_turn_after_moves(len(moves))
        self._put(f"position fen {fen} moves {' '.join(moves)}")
        if (
            self._full_move_count() != expected_new_fullmove_count
            or self._is_whites_turn() != should_be_whites_turn_after
        ):
            self.set_fen_position(old_fen)
            raise ValueError(
                f"Incorrect move sequence sent to Stockfish. The wrapper has reset the position back to {old_fen}."
            )

    def make_moves_from_start(self, moves: list[str] | None = None) -> None:
        """Sets the position by making a sequence of moves from the starting position of chess.

        `moves`

        - A list of moves to set this position on the board. Must be in pure algebraic coordinate notation.

        Example:

        >>> stockfish.make_moves_from_start(['e2e4', 'e7e5'])
        """
        self._make_moves_from_given_position(
            [] if moves is None else moves,
            "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        )

    def make_moves_from_current_position(self, moves: list[str]) -> None:
        """Sets a new position by playing the moves from the current position.

        `moves`

        - A list of moves to play in the current position, in order to reach a new position. Must be in
          pure algebraic coordinate notation.

        Example:

        >>> stockfish.make_moves_from_current_position(["g4d7", "a8b8", "f1d1"])
        """
        self._make_moves_from_given_position(moves, self.get_fen_position())

    def _expected_full_move_increase(self, num_moves: int) -> int:
        return int(num_moves / 2) + (
            0 if num_moves % 2 == 0 or self._is_whites_turn() else 1
        )

    def _is_whites_turn(self) -> bool:
        return " w " in self.get_fen_position()

    def _will_be_whites_turn_after_moves(self, num_moves: int) -> bool:
        return self._is_whites_turn() == (num_moves % 2 == 0)

    def _full_move_count(self) -> int:
        return int(self.get_fen_position().split(" ")[-1])

    def get_board_visual(self, perspective_white: bool = True) -> str:
        """Returns a visual representation of the chessboard in the current position.

        Args:

            perspective_white:

                Whether the board should be displayed from White's perspective. If False, the board is shown from Black's perspective.

        Example return value::

            +---+---+---+---+---+---+---+---+
            | r | n | b | q | k | b | n | r | 8
            +---+---+---+---+---+---+---+---+
            | p | p | p | p | p | p | p | p | 7
            +---+---+---+---+---+---+---+---+
            |   |   |   |   |   |   |   |   | 6
            +---+---+---+---+---+---+---+---+
            |   |   |   |   |   |   |   |   | 5
            +---+---+---+---+---+---+---+---+
            |   |   |   |   |   |   |   |   | 4
            +---+---+---+---+---+---+---+---+
            |   |   |   |   |   |   |   |   | 3
            +---+---+---+---+---+---+---+---+
            | P | P | P | P | P | P | P | P | 2
            +---+---+---+---+---+---+---+---+
            | R | N | B | Q | K | B | N | R | 1
            +---+---+---+---+---+---+---+---+
              a   b   c   d   e   f   g   h
        """
        self._put("d")
        board_rep_lines: list[str] = []
        count_lines: int = 0
        while count_lines < 17:
            board_str: str = self._read_line()
            if "+" in board_str or "|" in board_str:
                count_lines += 1
                if perspective_white:
                    board_rep_lines.append(f"{board_str}")
                else:
                    # If the board is to be shown from black's point of view, all lines are
                    # inverted horizontally and at the end the order of the lines is reversed.
                    board_part = board_str[:33]
                    # To keep the displayed numbers on the right side,
                    # only the string representing the board is flipped.
                    number_part = board_str[33:] if len(board_str) > 33 else ""
                    board_rep_lines.append(f"{board_part[::-1]}{number_part}")
        if not perspective_white:
            board_rep_lines = board_rep_lines[::-1]
        board_str = self._read_line()
        if "a   b   c" in board_str:
            # Engine being used is recent enough to have coordinates, so add them:
            board_rep_lines.append(
                f"  {board_str if perspective_white else board_str[::-1]}"
            )
        self._discard_remaining_stdout_lines("Checkers")
        # "Checkers" is in the last line outputted by Stockfish for the "d" command.
        return "\n".join(board_rep_lines) + "\n"

    def get_fen_position(self) -> str:
        """
        Returns a string of the current board position in Forsyth-Edwards notation (FEN).
        For example: `rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1`
        """
        self._put("d")
        while True:
            text = self._read_line()
            split_text = text.split(" ")
            if split_text[0] == "Fen:":
                self._discard_remaining_stdout_lines("Checkers")
                return " ".join(split_text[1:])

    def info(self) -> None:
        """*Discontinued, replaced by the more powerful `raw_stockfish_output`*."""

        raise NotImplementedError(
            """
    This function has been discontinued, replaced by `raw_stockfish_output`.
    The latter stores all the raw output, and from multiple functions. To replicate the output that `info` used to give
    (i.e., the last 'info' line in the raw Stockfish output from the last time `get_best_move`/`get_best_move_time`
    was called), do:
    `stockfish.raw_stockfish_output(stockfish.get_best_move)[-2]` or
    `stockfish.raw_stockfish_output(stockfish.get_best_move_time)[-2]`
    """
        )

    def raw_stockfish_output(self, func: Func) -> list[str]:
        """
        Returns a list of strings, representing the raw Stockfish output (separated by each newline) from the
        last time you called the specified function `func`. Note that the newlines themselves are removed.

        Example:

        >>> stockfish.get_top_moves(3) # to keep this example short, assume depth is set to only 3
        >>> stockfish.raw_stockfish_output(stockfish.get_top_moves)
        [
            'info string Available processors: 0-9',
            'info string Using 1 thread',
            'info string NNUE evaluation using nn-c288c895ea92.nnue (125MiB, (102384, 1024, 15, 32, 1))',
            'info string NNUE evaluation using nn-37f18f62d772.nnue (6MiB, (22528, 128, 15, 32, 1))',
            'info string Network replica 1: Local memory. Shared memory not supported by the OS. Local allocation fallback.',
            'info depth 1 seldepth 2 multipv 1 score mate 1 wdl 1000 0 0 nodes 93 nps 93000 hashfull 0 tbhits 0 time 1 pv e7g7',
            'info depth 1 seldepth 3 multipv 2 score mate 1 wdl 1000 0 0 nodes 93 nps 93000 hashfull 0 tbhits 0 time 1 pv e7f8',
            'info depth 1 seldepth 3 multipv 3 score mate 1 wdl 1000 0 0 nodes 93 nps 93000 hashfull 0 tbhits 0 time 1 pv e7d8',
            'info depth 2 seldepth 2 multipv 1 score mate 1 wdl 1000 0 0 nodes 177 nps 177000 hashfull 0 tbhits 0 time 1 pv e7g7',
            'info depth 2 seldepth 2 multipv 2 score mate 1 wdl 1000 0 0 nodes 177 nps 177000 hashfull 0 tbhits 0 time 1 pv e7f8',
            'info depth 2 seldepth 2 multipv 3 score mate 1 wdl 1000 0 0 nodes 177 nps 177000 hashfull 0 tbhits 0 time 1 pv e7d8',
            'info depth 3 seldepth 2 multipv 1 score mate 1 wdl 1000 0 0 nodes 261 nps 261000 hashfull 0 tbhits 0 time 1 pv e7g7',
            'info depth 3 seldepth 2 multipv 2 score mate 1 wdl 1000 0 0 nodes 261 nps 261000 hashfull 0 tbhits 0 time 1 pv e7f8',
            'info depth 3 seldepth 2 multipv 3 score mate 1 wdl 1000 0 0 nodes 261 nps 261000 hashfull 0 tbhits 0 time 1 pv e7d8',
            'bestmove e7g7'
        ]
        """
        try:
            return copy.copy(self._raw_stockfish_output[func.__name__])
        except KeyError:
            raise ValueError(f"No output recorded for {func.__name__}!")

    def set_skill_level(self, skill_level: int = 20) -> None:
        """Sets the skill level of the stockfish engine.

        `skill_level`

        - Skill Level option between 0 (weakest level) and 20 (full strength).

        Example:

        >>> stockfish.set_skill_level(10)
        """
        self.update_engine_parameters(
            {"UCI_LimitStrength": False, "Skill Level": skill_level}
        )

    def set_elo_rating(self, elo_rating: int) -> None:
        """Sets the elo rating of the Stockfish engine, ignoring skill level.

        Note that by default, Stockfish uses a skill level of 20 (ignoring elo), which is full strength.
        So you should only call `set_elo_rating` if you want Stockfish to instead ignore skill level and play
        at a specified elo strength.

        `elo_rating`

        - Gets Stockfish to approximate the strength of the given elo.

        Example:

        >>> stockfish.set_elo_rating(2500)
        """
        self.update_engine_parameters(
            {"UCI_LimitStrength": True, "UCI_Elo": elo_rating}
        )

    def resume_full_strength(self) -> None:
        """Puts Stockfish back to full strength, if you've previously lowered the elo or skill level.

        Example:

        >>> stockfish.resume_full_strength()
        """
        self.update_engine_parameters({"UCI_LimitStrength": False, "Skill Level": 20})

    def set_depth(self, depth: int = 15) -> None:
        """Sets the search depth of the Stockfish engine.

        `depth`

        - The depth should be a positive integer.

        Example:

        >>> stockfish.set_depth(16)
        """
        if depth < 1:
            raise ValueError("depth must be positive")
        self._depth = depth

    def get_depth(self) -> int:
        """Returns an int conveying the configured search depth."""
        return self._depth

    def set_num_nodes(self, num_nodes: int = 1000000) -> None:
        """Sets the number of nodes for Stockfish to explore during its search.

        `num_nodes`

        - Number of nodes for Stockfish to search.

        Example:

        >>> stockfish.set_num_nodes(1000000)
        """
        if num_nodes < 1:
            raise ValueError("num_nodes must be positive")
        self._num_nodes: int = num_nodes

    def get_num_nodes(self) -> int:
        """Returns the configured number of nodes for Stockfish to search."""
        return self._num_nodes

    def set_turn_perspective(self, turn_perspective: bool = True) -> None:
        """Sets the turn perspective of centipawn and WDL evaluations.

        `turn_perspective`

        - Represents whether the perspective of evaluation should be turn-based
          (i.e., positive if it favours whose turn it is, which is what Stockfish does by default).
          This function's default value for the `turn_perspective` parameter is `True`;
          if `False`, subsequent evaluations will be from White's perspective.

        Example:

        >>> stockfish.set_turn_perspective(False)
        """
        self._turn_perspective = turn_perspective

    def get_turn_perspective(self) -> bool:
        """Returns whether centipawn and WDL values are set from turn perspective."""
        return self._turn_perspective

    def get_best_move(
        self, wtime: int | None = None, btime: int | None = None
    ) -> str | None:
        """Returns a string of the best move in pure algebraic coordinate notation, or None if it's a mate now.

        If both `wtime` and `btime` aren't provided, the current depth is used for the search.

        `wtime`

        - Time for white player in milliseconds.

        `btime`

        - Time for black player in milliseconds.

        Example:

        >>> stockfish.get_best_move()
        'e2e4'
        """
        if wtime is not None or btime is not None:
            self._go_remaining_time(wtime, btime)
        else:
            self._go()
        return self._get_best_move_from_sf_popen_process(self.get_best_move)

    def get_best_move_time(self, time: int = 1000) -> str | None:
        """Returns a string of the best move in the current position after a determined search time (milliseconds).

        Example:

        >>> stockfish.get_best_move_time(1000)
        'e2e4'
        """
        self._go_time(time)
        return self._get_best_move_from_sf_popen_process(self.get_best_move_time)

    def start_streaming(self, max_depth: int | None) -> None:
        """Starts a search in the current position, and returns immediately. The engine keeps searching
        deeper in the background until it reaches `max_depth`, or until `stop_streaming()` is called.
        While streaming, any other function that talks to the engine raises a `RuntimeError`.

        Use `get_streaming_info()` or `iter_streaming_info()` to read the results.

        `stop_streaming()` must always be called to end the stream, even if the engine has already
        reached `max_depth` and ended the search by itself. Until it's called, other functions that
        talk to the engine will raise a `RuntimeError`.

        `max_depth`

        - The depth at which the search ends (a positive integer), or `None` to search until stopped.
          Setting a max depth is recommended, so that the engine can't end up searching forever even if
          you forget to call `stop_streaming()`.

        Example:

        >>> stockfish.start_streaming(None)
        """
        if max_depth is not None and max_depth < 1:
            raise ValueError("max_depth must be positive")
        if self._stream_thread is not None:
            raise RuntimeError("Already streaming.")
        if not self._stockfish.stdout:
            raise BrokenPipeError()
        # The engine can't output more lines per depth than there are legal moves.
        lines_per_depth = max(
            1, min(self._parameters.multipv, len(self.get_perft(1)[1]))
        )
        self._put("go infinite" if max_depth is None else f"go depth {max_depth}")
        self._stream = StreamState(lines_per_depth, done=False)
        self._stream_thread = threading.Thread(
            target=stream_reader,
            args=(self._stockfish.stdout, self._stream, self._debug_view),
            daemon=True,
        )
        self._stream_thread.start()

    def get_streaming_info(self) -> list[str]:
        """Returns the raw `info` lines from the deepest depth the stream has completed so far (one line
        per multipv line), or an empty list if no depth has been completed yet. It returns immediately,
        so it can return the same depth again if the engine hasn't finished the next one.
        After `stop_streaming()`, it keeps returning the last depth reached.

        Example:

        >>> stockfish.get_streaming_info()
        ['info depth 22 seldepth 30 multipv 1 score cp 31 nodes 1203322 nps 1500000 ... pv e2e4 e7e5 g1f3']
        """
        state = self._stream
        with state.cond:
            if state.error is not None:
                raise state.error
            return list(state.history[-1]) if state.history else []

    def iter_streaming_info(self) -> Iterator[list[str]]:
        """Returns a generator that yields the raw `info` lines of each depth as it's completed, starting
        with the first depth of the current (or most recent) stream. It blocks while waiting for the next
        depth, and ends once the stream has stopped and all its depths have been yielded.
        Only the 256 most recent depths are kept, so a consumer that falls further behind than that skips ahead.

        Example:

        >>> stockfish.start_streaming(None)
        >>> for lines in stockfish.iter_streaming_info():
        ...     print(lines[0])
        ...     if "depth 30 " in lines[0]:
        ...         break
        >>> stockfish.stop_streaming()
        """
        return self._stream.snapshots()

    def stop_streaming(self) -> None:
        """Stops the stream.
        The engine can be used normally again afterwards.

        If the engine crashed during the stream, the resulting `StockfishException` is raised here (once).
        The last depth reached is still available from `get_streaming_info()` afterwards.

        Example:

        >>> stockfish.stop_streaming()
        """
        if self._stream_thread is None:
            raise RuntimeError("Not currently streaming.")
        try:
            if self._stockfish.poll() is None and self._stockfish.stdin:
                self._stockfish.stdin.write("stop\n")
                self._stockfish.stdin.flush()
        except OSError:
            pass  # The process has died; the streaming thread will report it.
        self._stream_thread.join()
        self._stream_thread = None
        error, self._stream.error = self._stream.error, None
        if error is not None:
            raise error

    def _get_best_move_from_sf_popen_process(
        self, store_raw_output_for: Func | None
    ) -> str | None:
        """Precondition - a "go" command must have been sent to SF before calling this function.
        This function needs existing output to read from the SF popen process."""

        last_line_split = self._get_sf_go_command_output(store_raw_output_for)[
            -1
        ].split(" ")
        return None if last_line_split[1] == "(none)" else last_line_split[1]

    def _get_sf_go_command_output(self, store_raw_output_for: Func | None) -> list[str]:
        """
        Precondition - a "go" command must have been sent to SF before calling this function.
        This function needs existing output to read from the SF popen process.

        A list of strings is returned, where each string represents a line of output."""

        lines: list[str] = []
        while True:
            lines.append(self._read_line())
            if lines[-1].startswith("bestmove"):
                # The "bestmove" line is the last line of the output.
                if store_raw_output_for:
                    self._raw_stockfish_output[store_raw_output_for.__name__] = (
                        copy.copy(lines)
                    )
                return lines

    @staticmethod
    def _is_fen_syntax_valid(fen: str) -> bool:
        # Code for this function taken from: https://gist.github.com/Dani4kor/e1e8b439115878f8c6dcf127a4ed5d3e
        # Some small changes have been made to the code.
        if not re.match(
            r"^\s*(((?:[rnbqkpRNBQKP1-8]+/){7})[rnbqkpRNBQKP1-8]+)\s+([bw])\s+(-|[KQkq]{1,4}|[ABCDEFGHabcdefgh]{1,4})\s+(-|[a-h][1-8])\s+(\d+\s+\d+)\s*$",
            fen,
        ):
            return False

        fen_fields = fen.split()

        if (
            len(fen_fields) != 6
            or len(fen_fields[0].split("/")) != 8
            or any(x not in fen_fields[0] for x in "Kk")
            or any(not fen_fields[x].isdigit() for x in (4, 5))
            or int(fen_fields[4]) >= int(fen_fields[5]) * 2
        ):
            return False

        for fen_part in fen_fields[0].split("/"):
            field_sum: int = 0
            previous_was_digit: bool = False
            for c in fen_part:
                if "1" <= c <= "8":
                    if previous_was_digit:
                        return False  # Two digits next to each other.
                    field_sum += int(c)
                    previous_was_digit = True
                elif c in Stockfish._PIECE_CHARS:
                    field_sum += 1
                    previous_was_digit = False
                else:
                    return False  # Invalid character.
            if field_sum != 8:
                return False  # One of the rows doesn't have 8 columns.
        return True

    def is_fen_valid(self, fen: str) -> bool:
        """Returns whether the FEN string is (likely) valid.

        Example:

        >>> stockfish.is_fen_valid("rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1")
        True
        """
        if not Stockfish._is_fen_syntax_valid(fen):
            return False
        temp_sf: Stockfish = Stockfish(path=self._path, parameters={"Hash": 1})
        # Using a new temporary SF instance, in case the fen is an illegal position that causes
        # the SF process to crash.
        best_move: str | None = None
        if any(c in fen.split()[2].lower() for c in "abcdefgh"):
            temp_sf.update_engine_parameters({"UCI_Chess960": True})
        temp_sf.set_fen_position(fen)
        try:
            temp_sf._put("go depth 10")
            best_move = temp_sf._get_best_move_from_sf_popen_process(None)
        except StockfishException:
            # If a StockfishException is thrown, then it happened in read_line() since the SF process crashed.
            # This is likely due to the position being illegal, so set the var to false:
            return False
        else:
            return best_move is not None
        finally:
            temp_sf.__del__()
            # Calling this function before returning from either the except or else block above.
            # The __del__ function should generally be called implicitly by python when this
            # temp_sf object goes out of scope, but calling it explicitly guarantees this will happen.

    def is_move_legal(self, move_value: str) -> bool:
        """Returns if the passed in move is legal.

        `move_value`

        - New move value in pure algebraic coordinate notation.

        Example:

        >>> stockfish.is_move_legal("f4f5")
        False
        """
        return move_value in self.get_perft(1)[1]

    def get_wdl_stats(
        self, get_as_tuple: bool = False, time: int | None = None
    ) -> list[int] | tuple[int, int, int] | None:
        """Returns Stockfish's win/draw/loss stats for the side to move; given as a list or tuple of three integers,
        unless the game is over (in which case `None` is returned).

        `get_as_tuple`

        - Option to return the wdl stats as a tuple instead of a list. Default is `False`.

        `time`

        - Time for Stockfish to search (milliseconds). If provided, will be used instead of the current depth.

        Example:

        >>> stockfish.get_wdl_stats()
        [63, 930, 7]
        """

        if not self.does_current_engine_version_have_wdl_option():
            raise RuntimeError(
                "Your version of Stockfish isn't recent enough to have the UCI_ShowWDL option."
            )
        if self._on_weaker_setting():
            self._weaker_setting_warning(
                """Note that even though you've set Stockfish to play on a weaker elo or skill level,"""
                + """ get_wdl_stats will still return full strength Stockfish's wdl stats of the position."""
            )

        if time is None:
            self._go()
        else:
            self._go_time(time)
        lines = self._get_sf_go_command_output(self.get_wdl_stats)
        if lines[-1].startswith("bestmove (none)"):
            return None
        split_line = [line.split(" ") for line in lines if " multipv 1 " in line][-1]
        wdl_index = split_line.index("wdl")
        wdl_stats = [int(split_line[i]) for i in range(wdl_index + 1, wdl_index + 4)]
        return (wdl_stats[0], wdl_stats[1], wdl_stats[2]) if get_as_tuple else wdl_stats

    def does_current_engine_version_have_wdl_option(self) -> bool:
        """Returns whether the user's version of Stockfish has the option to display WDL stats."""
        self._put("uci")
        while True:
            splitted_text = self._read_line().split(" ")
            if splitted_text[0] == "uciok":
                return False
            if "UCI_ShowWDL" in splitted_text:
                self._discard_remaining_stdout_lines("uciok")
                return True

    def get_evaluation(self, searchtime: int | None = None) -> dict[str, str | int]:
        """
        Performs a search to evaluate the current position, and returns a dictionary of two
        key-value pairs: `{str: str, str: int}`.

        The first key is "type", and its value will be either "cp" or "mate". This describes the type of evaluation (centipawns or mate in x).

        The second key is "value", and its value will be some int (representing either centipawns or mate in x, depending on the aforementioned "type").

        `searchtime`

        - The time for Stockfish to evaluate (milliseconds). If left as `None`, the currently configured
          search depth will be used (call `get_depth()` to see it).

        Example:

        >>> stockfish.get_evaluation()
        {'type': 'cp', 'value': 50}
        """

        if self._on_weaker_setting():
            self._weaker_setting_warning(
                """Note that even though you've set Stockfish to play on a weaker elo or skill level,"""
                + """ get_evaluation will still return full strength Stockfish's evaluation of the position."""
            )
        compare: int = (
            1 if self.get_turn_perspective() or self._is_whites_turn() else -1
        )
        # If the user wants the evaluation specified relative to who is to move, this will be done.
        # Otherwise, the evaluation will be in terms of white's side (positive meaning advantage white,
        # negative meaning advantage black).
        if searchtime is None:
            self._go()
        else:
            self._go_time(searchtime)
        lines = self._get_sf_go_command_output(self.get_evaluation)
        split_line = [line.split(" ") for line in lines if line.startswith("info")][-1]
        score_index = split_line.index("score")
        eval_type, val = split_line[score_index + 1], split_line[score_index + 2]
        return {"type": eval_type, "value": int(val) * compare}

    def get_static_eval(self) -> float | None:
        """
        Sends the 'eval' command to stockfish to get the static evaluation. The current position is
        'directly' evaluated -- i.e., no search is involved.

        Returns a float representing the static eval, unless one side is in check or checkmated, in which case None is returned.
        """

        # Stockfish gives the static eval from white's perspective:
        compare: int = (
            1 if not self.get_turn_perspective() or self._is_whites_turn() else -1
        )
        self._put("eval")
        while True:
            text = self._read_line()
            if any(
                text.startswith(x) for x in ("Final evaluation", "Total Evaluation")
            ):
                static_eval = text.split()[2]
                if " none " not in text:
                    self._read_line()
                    # Consume the remaining line (for some reason `eval` outputs an extra newline)
                if static_eval == "none":
                    if "(in check)" not in text:
                        raise RuntimeError()
                    return None
                return float(static_eval) * compare

    def get_top_moves(
        self,
        num_top_moves: int = 5,
        verbose: bool = False,
        num_nodes: int = 0,
    ) -> list[dict[str, str | int | None]]:
        """
        Returns a list of dictionaries representing the top moves in the position. Each dictionary contains keys for
        `Move`, `Centipawn`, and `Mate`. The corresponding value for either the `Centipawn` or `Mate` key will be `None`.
        If there are no moves in the position, an empty list is returned.

        If `verbose` is `True`, the dictionary will also include the following keys: `SelectiveDepth`, `Time`,
        `Nodes`, `NodesPerSecond`, `MultiPVNumber`, `PVMoves`, and `WDL` (if available).

        `num_top_moves`

        - The number of moves for which to return information, assuming there are at least that many legal moves.
          Default is 5. Note that this will temporarily replace the engine's current multipv value.

        `verbose`

        - Option to include the full info from the engine in the returned dictionary, including seldepth,
          multipv, time, nodes, nps, wdl (if available), and pv. Default is `False`.

        `num_nodes`

        - Option to search until a certain number of nodes have been searched, instead of depth. Default is 0.

        Example:

        >>> stockfish.get_top_moves(2)
        [{'Move': 'e2e4', 'Centipawn': 32, 'Mate': None}, {'Move': 'd2d4', 'Centipawn': 31, 'Mate': None}]
        """
        if num_top_moves <= 0:
            raise ValueError("num_top_moves is not a positive number.")
        if self._on_weaker_setting():
            self._weaker_setting_warning(
                """Note that even though you've set Stockfish to play on a weaker elo or skill level,"""
                + """ get_top_moves will still return the top moves of full strength Stockfish."""
            )

        # remember global values
        old_multipv: int = self._parameters.multipv
        old_num_nodes: int = self._num_nodes

        # to get number of top moves, we use Stockfish's MultiPV option (i.e., multiple principal variations).
        # set MultiPV to num_top_moves requested
        if num_top_moves != self._parameters.multipv:
            self._set_option("MultiPV", num_top_moves)

        # start engine. will go until reaches self._depth or self._num_nodes
        if num_nodes == 0:
            self._go()
        else:
            self._num_nodes = num_nodes
            self._go_nodes()

        lines: list[list[str]] = [
            line.split(" ")
            for line in self._get_sf_go_command_output(self.get_top_moves)
        ]

        # Stockfish is now done evaluating the position,
        # and the output is stored in the list 'lines'
        top_moves: list[dict[str, str | int | None]] = []

        # Set perspective of evaluations. If get_turn_perspective() is True, or white to move,
        # use Stockfish's values -- otherwise, invert values.
        perspective: int = (
            1 if self.get_turn_perspective() or self._is_whites_turn() else -1
        )

        # loop through Stockfish output lines in reverse order
        for line in reversed(lines):
            # If the line is a "bestmove" line, and the best move is "(none)", then
            # there are no top moves, and we're done. Otherwise, continue with the next line.
            if line[0] == "bestmove":
                if line[1] == "(none)":
                    top_moves = []
                    break
                continue

            # if the line has no relevant info, we're done
            if ("multipv" not in line) or ("depth" not in line):
                break

            # if we're searching depth and the line is not our desired depth, we're done
            if (num_nodes == 0) and (int(self._pick(line, "depth")) != self._depth):
                break

            # if we're searching nodes and the line has less than desired number of nodes, we're done
            if (num_nodes > 0) and (int(self._pick(line, "nodes")) < self._num_nodes):
                break

            move_evaluation = MoveEvaluation(
                move=self._pick(line, "pv"),
                # get cp if available
                centipawn=(
                    int(self._pick(line, "cp")) * perspective if "cp" in line else None
                ),
                # get mate if available
                mate=(
                    int(self._pick(line, "mate")) * perspective
                    if "mate" in line
                    else None
                ),
            )

            # add more info if verbose
            if verbose:
                move_evaluation.time = int(self._pick(line, "time"))
                move_evaluation.nodes = int(self._pick(line, "nodes"))
                move_evaluation.multipv_number = int(self._pick(line, "multipv"))
                move_evaluation.nodes_per_second = int(self._pick(line, "nps"))
                move_evaluation.selective_depth = int(self._pick(line, "seldepth"))
                move_evaluation.pv_moves = " ".join(self._pick_range(line, "pv"))

                # add wdl if available
                if self.does_current_engine_version_have_wdl_option():
                    move_evaluation.wdl = " ".join(
                        [self._pick(line, "wdl", x) for x in (1, 2, 3)][::perspective]
                    )

            # add move to list of top moves
            top_moves.insert(0, move_evaluation.to_dict())

        # reset MultiPV to global value
        if old_multipv != self._parameters.multipv:
            self._set_option("MultiPV", old_multipv)

        # reset self._num_nodes to global value
        if old_num_nodes != self._num_nodes:
            self._num_nodes = old_num_nodes

        return top_moves

    def get_perft(self, depth: int) -> tuple[int, dict[str, int]]:
        """
        Returns a tuple with perft information of the current position for a given search depth.

        The first element of the tuple is the total number of leaf nodes at the specified depth.

        The second element is a dictionary. Each legal move in the current position are keys, and their associated values are the number of leaf nodes (at the specified depth) for that move.

        Example:

        >>> stockfish.get_perft(3)
        (8902, {'a2a3': 380, 'b2b3': 420, 'c2c3': 420, 'd2d3': 539, 'e2e3': 599, 'f2f3': 380, 'g2g3': 420, 'h2h3': 380, 'a2a4': 420, 'b2b4': 421, 'c2c4': 441, 'd2d4': 560, 'e2e4': 600, 'f2f4': 401, 'g2g4': 421, 'h2h4': 420, 'b1a3': 400, 'b1c3': 440, 'g1f3': 440, 'g1h3': 400})
        """
        if depth < 1:
            raise ValueError("depth must be positive")

        self._go_perft(depth)

        move_possibilities: dict[str, int] = {}
        num_nodes = 0

        while True:
            line = self._read_line()
            if line == "" or line.startswith("info"):
                continue
            if "searched" in line:
                num_nodes = int(line.split(":")[1])
                break
            move, num = line.split(":")
            if move in move_possibilities:
                raise RuntimeError(
                    "If you're playing chess960, make sure to set `UCI_Chess960` to `true`!"
                )
            move_possibilities[move] = int(num)
        self._read_line()  # Consumes the remaining newline stockfish outputs.

        return num_nodes, move_possibilities

    def flip(self) -> None:
        """Flip the side to move"""
        self._put("flip")

    def _pick(self, line: list[str], value: str, offset: int = 1) -> str:
        return self._pick_range(line, value, offset, 1)[0]

    def _pick_range(
        self, line: list[str], value: str, offset: int = 1, count: int | None = None
    ) -> list[str]:
        start = line.index(value) + offset
        return line[start:] if count is None else line[start : start + count]

    def get_what_is_on_square(self, square: str) -> Piece | None:
        """
        Returns a member of the `Piece` enum (or `None`), representing the piece currently on `square`
        (which should be given as an algebraic coordinate).

        Example:

        >>> stockfish.get_what_is_on_square("e1")
        Piece.WHITE_KING
        """

        file_letter: str = square[0].lower()
        rank_num: int = int(square[1])
        if (
            len(square) != 2
            or file_letter < "a"
            or file_letter > "h"
            or square[1] < "1"
            or square[1] > "8"
        ):
            raise ValueError(
                "square argument to the get_what_is_on_square function isn't valid."
            )
        rank_visual: str = self.get_board_visual().splitlines()[17 - 2 * rank_num]
        piece_as_char: str = rank_visual[2 + (ord(file_letter) - ord("a")) * 4]
        return None if piece_as_char == " " else Stockfish.Piece(piece_as_char)

    def will_move_be_a_capture(self, move_value: str) -> Capture:
        """
        Returns a member of the `Stockfish.Capture` enum, representing whether the proposed move will be a
        direct capture, en passant, or not a capture at all.

        `move_value`

        - The proposed move, in the notation that Stockfish uses. E.g., "e2e4", "g1f3", etc.

        Example:

        >>> stockfish.will_move_be_a_capture("e2e4")
        False
        """
        if not self.is_move_legal(move_value):
            raise ValueError("The proposed move is not valid in the current position.")
        starting_square_piece: Stockfish.Piece | None = self.get_what_is_on_square(
            move_value[:2]
        )
        ending_square_piece: Stockfish.Piece | None = self.get_what_is_on_square(
            move_value[2:4]
        )
        if ending_square_piece is not None:
            if not self._parameters.uci_chess960:
                return Stockfish.Capture.DIRECT_CAPTURE
            # Check for Chess960 castling:
            castling_pieces = [
                [Stockfish.Piece.WHITE_KING, Stockfish.Piece.WHITE_ROOK],
                [Stockfish.Piece.BLACK_KING, Stockfish.Piece.BLACK_ROOK],
            ]
            if [starting_square_piece, ending_square_piece] in castling_pieces:
                return Stockfish.Capture.NO_CAPTURE
            return Stockfish.Capture.DIRECT_CAPTURE
        if move_value[2:4] == self.get_fen_position().split()[
            3
        ] and starting_square_piece in [
            Stockfish.Piece.WHITE_PAWN,
            Stockfish.Piece.BLACK_PAWN,
        ]:
            return Stockfish.Capture.EN_PASSANT
        return Stockfish.Capture.NO_CAPTURE

    def get_stockfish_major_minor_version(self) -> str:
        """Returns a string of the format {major_version}.{minor_version} for the Stockfish engine being used."""
        return self._version.major_minor

    def get_stockfish_major_version(self) -> int:
        """Returns the major version of the Stockfish engine being used."""
        return self._version.major

    def get_stockfish_minor_version(self) -> int:
        """Returns the minor version of the Stockfish engine being used."""
        return self._version.minor

    def get_stockfish_patch_version(self) -> str:
        """Returns the patch version of the Stockfish engine being used."""
        return self._version.patch

    def get_stockfish_sha_version(self) -> str:
        """Returns the build version of the Stockfish engine being used."""
        return self._version.sha

    def is_development_build_of_engine(self) -> bool:
        """Returns whether the version of Stockfish being used is a development build."""
        return self._version.is_dev_build

    def _set_stockfish_version(self) -> None:
        self._put("uci")
        # read version text:
        while True:
            line = self._read_line()
            if line.startswith("id name"):
                self._discard_remaining_stdout_lines("uciok")
                self._parse_stockfish_version(line.split(" ")[3])
                return

    def _parse_stockfish_version(self, version_text: str = "") -> None:
        try:
            self._version = StockfishVersion(text=version_text)

            # check if version is a development build, eg. dev-20221219-61ea1534
            if self._version.text.startswith("dev-"):
                self._version.is_dev_build = True

                # parse patch and sha from dev version text
                self._version.patch = self._version.text.split("-")[1]
                self._version.sha = self._version.text.split("-")[2]

                # get major.minor version as text from build date
                build_date = self._version.text.split("-")[1]
                date_string = f"{int(build_date[:4])}-{int(build_date[4:6]):02d}-{int(build_date[6:8]):02d}"
                self._version.text = self._get_stockfish_version_from_build_date(
                    date_string
                )

            # check if version is a development build, eg. 280322
            if len(self._version.text) == 6:
                self._version.is_dev_build = True

                # parse version number from DDMMYY
                self._version.patch = self._version.text

                # parse build date from dev version text
                build_date = self._version.text
                date_string = f"20{build_date[4:6]}-{build_date[2:4]}-{build_date[0:2]}"
                self._version.text = self._get_stockfish_version_from_build_date(
                    date_string
                )

            # parse version number for all versions
            self._version.major = int(self._version.text.split(".")[0])
            try:
                self._version.minor = int(self._version.text.split(".")[1])
            except IndexError:
                self._version.minor = 0
            self._version.major_minor = f"{self._version.major}.{self._version.minor}"
        except Exception as e:
            raise RuntimeError(
                "Unable to parse Stockfish version. You may be using an unsupported version of Stockfish."
            ) from e

    def _get_stockfish_version_from_build_date(self, date_string: str = "") -> str:
        date_object = datetime.datetime.strptime(date_string, "%Y-%m-%d")
        releases_datetime = {
            key: datetime.datetime.strptime(value, "%Y-%m-%d")
            for key, value in self._RELEASES.items()
        }
        key_for_date = None
        for key, value in releases_datetime.items():
            if value <= date_object and (
                key_for_date is None or value > releases_datetime[key_for_date]
            ):
                key_for_date = key
        if key_for_date is None:
            raise RuntimeError(
                "There was a problem with finding the release associated with the engine publish date."
            )
        return key_for_date

    def send_quit_command(self) -> None:
        """Sends the `quit` command to the Stockfish engine, getting the process to stop."""

        if self._stream_thread is not None:
            try:
                self.stop_streaming()
            except Exception:  # noqa: BLE001
                # E.g. the streaming thread can't be joined during interpreter shutdown. That thread
                # owns stdout, so quit by writing to stdin directly (`_put` would read stdout).
                self._stream_thread = None
                if self._stockfish.stdin and self._stockfish.poll() is None:
                    try:
                        self._stockfish.stdin.write("quit\n")
                        self._stockfish.stdin.flush()
                    except OSError:
                        pass
                    self._has_quit_command_been_sent = True
        if self._stockfish.poll() is None:
            self._put("quit")
            while self._stockfish.poll() is None:
                pass

    def __del__(self) -> None:
        Stockfish._del_counter += 1
        self.send_quit_command()

    class Piece(Enum):
        WHITE_PAWN = "P"
        BLACK_PAWN = "p"
        WHITE_KNIGHT = "N"
        BLACK_KNIGHT = "n"
        WHITE_BISHOP = "B"
        BLACK_BISHOP = "b"
        WHITE_ROOK = "R"
        BLACK_ROOK = "r"
        WHITE_QUEEN = "Q"
        BLACK_QUEEN = "q"
        WHITE_KING = "K"
        BLACK_KING = "k"

    class Capture(Enum):
        DIRECT_CAPTURE = "direct capture"
        EN_PASSANT = "en passant"
        NO_CAPTURE = "no capture"

    @dataclass
    class BenchmarkParameters:
        ttSize: int = 16
        threads: int = 1
        limit: int = 13
        fenFile: str = "default"
        limitType: str = "depth"
        evalType: str = "mixed"

        def __post_init__(self):
            self.ttSize = self.ttSize if self.ttSize in range(1, 128001) else 16
            self.threads = self.threads if self.threads in range(1, 513) else 1
            self.limit = self.limit if self.limit in range(1, 10001) else 13
            self.fenFile = (
                self.fenFile
                if self.fenFile.endswith(".fen") and os.path.isfile(self.fenFile)
                else "default"
            )
            self.limitType = (
                self.limitType
                if self.limitType in ["depth", "perft", "nodes", "movetime"]
                else "depth"
            )
            self.evalType = (
                self.evalType
                if self.evalType in ["mixed", "classical", "NNUE"]
                else "mixed"
            )

    def benchmark(self, params: BenchmarkParameters) -> str:
        """
        This function will run the `bench` command and return the final line of the raw Stockfish output
        (i.e., the line starting with "Nodes/second").

        It is an additional custom non-UCI command, mainly for debugging. Do not use this command during a search!

        `params`

        - An instance of the `Stockfish.BenchmarkParameters` class, that specifies the parameters with which you
          want to run the `bench` command.

        Example:

        >>> stockfish.benchmark(Stockfish.BenchmarkParameters(threads = 8))
        'Nodes/second    : 6498762'
        """

        self._put(
            f"bench {params.ttSize} {params.threads} {params.limit} {params.fenFile} {params.limitType} {params.evalType}"
        )
        while True:
            text = self._read_line()
            if text.split(" ")[0] == "Nodes/second":
                return text
