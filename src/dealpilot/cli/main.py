import typer

from dealpilot.cli import crm, extract, review, simulate

app = typer.Typer(help="DealPilot command line.", no_args_is_help=True)
app.add_typer(simulate.app, name="simulate")
app.add_typer(extract.app, name="extract")
app.add_typer(crm.app, name="crm")
app.add_typer(review.app, name="review")

if __name__ == "__main__":
    app()
