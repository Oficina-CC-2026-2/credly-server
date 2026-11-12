"""Official NFC-e QR code addresses of every Brazilian state.

The addresses are the production ones published by ENCAT, as kept by the
sped-nfe library (storage/wsnfe_4.00_mod65.xml, November 2026). Each state may
only reach hosts of its own government domain.

The Distrito Federal publishes http://www.fazenda.df.gov.br/nfce/qrcode,
which redirects to the HTTPS address used here.
"""

from app.application.nfce import SefazPortal
from app.infrastructure.nfce.state_portal import HttpGetter, PortalAddress, StateSefazPortal

STATE_PORTAL_ADDRESSES: dict[str, PortalAddress] = {
    "AC": PortalAddress("http://www.sefaznet.ac.gov.br/nfce/qrcode", ("sefaznet.ac.gov.br",)),
    "AL": PortalAddress(
        "http://nfce.sefaz.al.gov.br/QRCode/consultarNFCe.jsp", ("sefaz.al.gov.br",)
    ),
    "AM": PortalAddress(
        "https://sistemas.sefaz.am.gov.br/nfceweb/consultarNFCe.jsp", ("sefaz.am.gov.br",)
    ),
    "AP": PortalAddress("https://www.sefaz.ap.gov.br/nfce/nfcep.php", ("sefaz.ap.gov.br",)),
    "BA": PortalAddress(
        "http://nfe.sefaz.ba.gov.br/servicos/nfce/qrcode.aspx", ("sefaz.ba.gov.br",)
    ),
    "CE": PortalAddress("http://nfce.sefaz.ce.gov.br/pages/ShowNFCe.html", ("sefaz.ce.gov.br",)),
    "DF": PortalAddress(
        "https://ww1.receita.fazenda.df.gov.br/DecVisualizador/Nfce/qrcode",
        ("fazenda.df.gov.br",),
    ),
    "ES": PortalAddress(
        "http://app.sefaz.es.gov.br/ConsultaNFCe/qrcode.aspx", ("sefaz.es.gov.br",)
    ),
    "GO": PortalAddress(
        "https://nfeweb.sefaz.go.gov.br/nfeweb/sites/nfce/danfeNFCe", ("sefaz.go.gov.br",)
    ),
    "MA": PortalAddress(
        "http://www.nfce.sefaz.ma.gov.br/portal/consultarNFCe.jsp", ("sefaz.ma.gov.br",)
    ),
    "MG": PortalAddress(
        "https://portalsped.fazenda.mg.gov.br/portalnfce/sistema/qrcode.xhtml",
        ("fazenda.mg.gov.br",),
    ),
    "MS": PortalAddress("http://www.dfe.ms.gov.br/nfce/qrcode", ("dfe.ms.gov.br",)),
    "MT": PortalAddress("http://www.sefaz.mt.gov.br/nfce/consultanfce", ("sefaz.mt.gov.br",)),
    "PA": PortalAddress(
        "https://appnfc.sefa.pa.gov.br/portal/view/consultas/nfce/nfceForm.seam",
        ("sefa.pa.gov.br",),
    ),
    "PB": PortalAddress("http://www.sefaz.pb.gov.br/nfce", ("sefaz.pb.gov.br", "receita.pb.gov.br")),
    "PE": PortalAddress("http://nfce.sefaz.pe.gov.br/nfce/consulta", ("sefaz.pe.gov.br",)),
    "PI": PortalAddress("http://www.sefaz.pi.gov.br/nfce/qrcode", ("sefaz.pi.gov.br",)),
    "PR": PortalAddress("http://www.fazenda.pr.gov.br/nfce/qrcode", ("fazenda.pr.gov.br",)),
    "RJ": PortalAddress(
        "https://consultadfe.fazenda.rj.gov.br/consultaNFCe/QRCode", ("fazenda.rj.gov.br",)
    ),
    "RN": PortalAddress("http://nfce.set.rn.gov.br/consultarNFCe.aspx", ("set.rn.gov.br",)),
    "RO": PortalAddress(
        "http://www.nfce.sefin.ro.gov.br/consultanfce/consulta.jsp", ("sefin.ro.gov.br",)
    ),
    "RR": PortalAddress("https://www.sefaz.rr.gov.br/servlet/qrcode", ("sefaz.rr.gov.br",)),
    "RS": PortalAddress(
        "https://www.sefaz.rs.gov.br/NFCE/NFCE-COM.aspx", ("sefaz.rs.gov.br", "svrs.rs.gov.br")
    ),
    "SC": PortalAddress("https://sat.sef.sc.gov.br/nfce/consulta", ("sef.sc.gov.br",)),
    "SE": PortalAddress("http://www.nfce.se.gov.br/nfce/qrcode", ("nfce.se.gov.br", "nfe.se.gov.br")),
    "SP": PortalAddress("https://www.nfce.fazenda.sp.gov.br/qrcode", ("fazenda.sp.gov.br",)),
    "TO": PortalAddress("http://www.sefaz.to.gov.br/nfce/qrcode", ("sefaz.to.gov.br",)),
}


def create_state_portals(http_client: HttpGetter | None = None) -> dict[str, SefazPortal]:
    """One portal per state, each restricted to its own hosts.

    `http_client` replaces the HTTP client of every portal (used in tests).
    """
    return {
        state: StateSefazPortal(state, address, http_client)
        for state, address in STATE_PORTAL_ADDRESSES.items()
    }
