from __future__ import annotations


class FunPayError(Exception):
    """Базовая ошибка клиента FunPay."""


class FunPayAuthError(FunPayError):
    """Сессия FunPay недействительна или отсутствует авторизация."""


class FunPayBlockedError(FunPayAuthError):
    """FunPay сообщил о блокировке или проверке доступа."""


class FunPayParseError(FunPayError):
    """Неожиданная или повреждённая разметка страницы FunPay."""


class FunPayUpdateError(FunPayError):
    """FunPay отклонил сохранение изменений лота."""


class FunPayRateLimitError(FunPayError):
    """Исчерпаны повторы после ограничения частоты запросов."""


class FunPayRequestError(FunPayError):
    """Сетевой или HTTP-сбой при обращении к FunPay."""
