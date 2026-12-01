"""Raspberry Pi LEDs and latch button (BCM pin numbers).

Uses gpiozero on the Pi. When GPIO is disabled in the config, or no pin
backend is available (e.g. a development laptop), a logging mock is used
so the same code runs everywhere.
"""

from __future__ import annotations

import logging
from typing import Protocol

from insect_detect.config import GpioConfig

log = logging.getLogger(__name__)


class Output(Protocol):
    def on(self) -> None: ...
    def off(self) -> None: ...
    @property
    def is_lit(self) -> bool: ...


class Input(Protocol):
    @property
    def is_pressed(self) -> bool: ...


class MockLED:
    def __init__(self, name: str, pin: int) -> None:
        self.name, self.pin, self._lit = name, pin, False

    def on(self) -> None:
        if not self._lit:
            log.debug("[mock] %s (GPIO%d) on", self.name, self.pin)
        self._lit = True

    def off(self) -> None:
        if self._lit:
            log.debug("[mock] %s (GPIO%d) off", self.name, self.pin)
        self._lit = False

    def set(self, state: bool) -> None:
        self.on() if state else self.off()

    @property
    def is_lit(self) -> bool:
        return self._lit

    def close(self) -> None:
        pass


class MockButton:
    def __init__(self, name: str, pin: int) -> None:
        self.name, self.pin = name, pin
        self.pressed = False  # tests can flip this

    @property
    def is_pressed(self) -> bool:
        return self.pressed

    def close(self) -> None:
        pass


class Board:
    """The LEDs and button from the hardware design.

    ``ssd_led``, ``button_led`` and ``camera_led`` are outputs; ``latch`` is the
    latching start button.
    """

    def __init__(self, cfg: GpioConfig) -> None:
        self.mock = True
        if cfg.enabled:
            try:
                from gpiozero import LED, Button

                self.ssd_led = LED(cfg.ssd_led_pin)
                self.button_led = LED(cfg.button_led_pin)
                self.camera_led = LED(cfg.camera_led_pin)
                self.latch = Button(cfg.latch_button_pin, pull_up=cfg.latch_pull_up,
                                    bounce_time=0.05)
                self.mock = False
            except Exception as e:  # no pin factory, not a Pi, pin busy...
                log.warning("GPIO unavailable (%s), using mock pins", e)
        if self.mock:
            self.ssd_led = MockLED("SSD_LED", cfg.ssd_led_pin)
            self.button_led = MockLED("BUTTON_LED", cfg.button_led_pin)
            self.camera_led = MockLED("CAMERA_LED", cfg.camera_led_pin)
            self.latch = MockButton("LATCH_BUTTON", cfg.latch_button_pin)

    @staticmethod
    def set(led: Output, state: bool) -> None:
        led.on() if state else led.off()

    def all_off(self) -> None:
        for led in (self.ssd_led, self.button_led, self.camera_led):
            led.off()

    def close(self) -> None:
        self.all_off()
        for dev in (self.ssd_led, self.button_led, self.camera_led, self.latch):
            dev.close()

    def __enter__(self) -> Board:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
