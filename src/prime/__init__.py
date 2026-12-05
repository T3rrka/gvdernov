"""Система мониторинга подписки ПРАЙМ."""

# На Windows и в корпоративной сети Python не видит корневые сертификаты
# из системного хранилища, и запросы к ЦБ падают с SSLError. truststore
# подключает системное хранилище к ssl до первого сетевого запроса.
try:
    import truststore
except ImportError:  # зависимость необязательна для офлайн-тестов
    pass
else:
    truststore.inject_into_ssl()
