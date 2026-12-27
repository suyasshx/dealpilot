import typer

from dealpilot.cli import (
    crm,
    documents,
    evals,
    extract,
    hubspot,
    outbox,
    review,
    simulate,
    status,
    tokens,
)

app = typer.Typer(help="DealPilot command line.", no_args_is_help=True)
app.add_typer(simulate.app, name="simulate")
app.add_typer(extract.app, name="extract")
app.add_typer(evals.app, name="eval")
app.add_typer(crm.app, name="crm")
app.add_typer(review.app, name="review")
app.add_typer(documents.email, name="email")
app.add_typer(documents.proposal, name="proposal")
app.add_typer(outbox.app, name="outbox")
app.add_typer(hubspot.app, name="hubspot")
app.add_typer(tokens.app, name="token")
app.command()(status.status)

if __name__ == "__main__":
    app()
