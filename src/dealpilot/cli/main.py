import typer

from dealpilot.cli import extract, simulate

app = typer.Typer(help="DealPilot command line.", no_args_is_help=True)
app.add_typer(simulate.app, name="simulate")
app.add_typer(extract.app, name="extract")

if __name__ == "__main__":
    app()
