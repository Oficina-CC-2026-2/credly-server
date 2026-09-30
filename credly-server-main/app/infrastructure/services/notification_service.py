#Faz o log do e-mail no console em ambiente de desenvolvimento.
import logging

logger = logging.getLogger("credly.notifications")

class NotificationService:
    def send_invite_email(self, email: str, invite_link: str):
        logger.info(f"[DEV NOTIFICATION] Convite enviado para: {email}")
        logger.info(f"[DEV NOTIFICATION] Link do convite: {invite_link}")
        print("\n==========================================")
        print(f"📧 EMAIL DE CONVITE ENVIADO PARA: {email}")
        print(f"🔗 LINK: {invite_link}")
        print("==========================================\n")