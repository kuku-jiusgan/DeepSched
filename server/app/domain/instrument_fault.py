class InstrumentFaultScheduleConflict(Exception):
    def __init__(self, message: str, impact: dict):
        super().__init__(message)
        self.impact = impact
