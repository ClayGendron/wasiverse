try {
  session.run("print(len(invoices))");
} catch (err) {
  console.log(err.code);
  console.log(err.message);
}
