from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from monolith.loader import Loaded


class Home(QWidget):
    def __init__(self, loaded: Loaded):
        super().__init__()
        layout = QVBoxLayout(self)
        title = QLabel("Home")
        title.setStyleSheet("font-weight: bold;")
        layout.addWidget(title)
        layout.addWidget(QLabel("Welcome to Goblin."))
        names = ", ".join(p.label for p in loaded.plugins) or "none"
        layout.addWidget(QLabel(f"Loaded: {names}"))
        for name, reason in loaded.failures.items():
            layout.addWidget(QLabel(f"Not loaded: {name} ({reason}). See the log for details."))
        layout.addStretch()
